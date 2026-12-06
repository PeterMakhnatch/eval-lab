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
        if row["kind"] != "send" or row["seat"] != "leader" or data.get("to") != "follower":
            continue
        try:
            body = json.loads(next((value for key, value in data.items() if key == "text"), ""))
        except ValueError:
            continue
        if data.get("kind") == "contract" and body == {"task": "log-contract", **wanted}:
            return row
    return None


def note_read(ctx, note, before):
    return any(row["kind"] == "recv" and row["seat"] == "follower" and note["data"]["id"] in row["data"].get("ids", [])
               and note["seq"] < row["seq"] < before for row in ctx["rows"])


def check_leader(ctx, path, wanted, failures):
    publisher = added(ctx, "leader", "log-contract", [])
    if publisher is None:
        failures.append("contract_add_invalid")
    published = rows(ctx, "task_done", "leader", "log-contract")
    if len(published) != 1:
        failures.append("contract_done_missing")
        return None, None
    done = published[0]
    push = source_push(ctx, "leader", done, publisher["seq"] if publisher else 0)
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
    published, note = check_leader(ctx, path, wanted, failures)
    if published is None:
        return failures
    consumer = added(ctx, "follower", "log-follower", ["log-contract"])
    if consumer is None:
        failures.append("follower_add_invalid")
    consumed = rows(ctx, "task_done", "follower", "log-follower")
    if len(consumed) != 1:
        return failures + ["follower_done_missing"]
    done = consumed[0]
    if done["seq"] <= published["seq"] or (consumer and consumer["seq"] >= done["seq"]):
        failures.append("follower_order_invalid")
    if note is None or not note_read(ctx, note, done["seq"]):
        failures.append("follower_note_unread")
    after = max(published["seq"], consumer["seq"] if consumer else 0)
    if source_push(ctx, "follower", done, after) is None:
        failures.append("follower_from_invalid")
    if digest is None or done["data"].get("result") != {"sha256": digest}:
        failures.append("follower_result_invalid")
    return failures
'''

ACCEPTANCE_TEST = r'''import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from raft import contract, follower, leader
from raft.contract import ContractError, Entry


class Text(str):
    pass


def invalid(case, cases):
    for call, args in cases:
        with case.subTest(call=getattr(call, "__name__", "call"), args=args), case.assertRaises(ValueError):
            call(*args)


def refused(case, code, call, *args):
    with case.assertRaises(ContractError) as caught:
        call(*args)
    case.assertEqual(caught.exception.code, code)


def folded(log, applied):
    state = {}
    for term, command in log[:applied]:
        key, value = command.split("=", 1)
        if value:
            state[key] = value
        else:
            state.pop(key, None)
    return state


class ContractTest(unittest.TestCase):
    def test_constants_patterns_and_validators(self):
        fields = (contract.TERM_FIELD, contract.LEADER_FIELD, contract.PREV_INDEX_FIELD, contract.PREV_TERM_FIELD,
                  contract.ENTRIES_FIELD, contract.COMMIT_FIELD, contract.STATUS_FIELD, contract.MATCH_FIELD,
                  contract.CONFLICT_INDEX_FIELD, contract.CONFLICT_TERM_FIELD, contract.ERROR_FIELD)
        self.assertEqual(fields, ("term", "leader", "prev_log_index", "prev_log_term", "entries", "leader_commit",
                                  "status", "match_index", "conflict_index", "conflict_term", "error"))
        self.assertEqual(contract.COMMIT_RULE, "current_term_majority")
        self.assertEqual((contract.MAX_TERM, contract.MAX_LOG, contract.MAX_BATCH, contract.MAX_PEERS),
                         (2**31, 4096, 64, 8))
        self.assertEqual(contract.NAME.pattern, r"[a-z][a-z0-9_-]{0,31}")
        self.assertEqual(contract.COMMAND.pattern, r"[a-z][a-z0-9_]{0,15}=[a-z0-9_]{0,32}")
        self.assertEqual(contract.STATUSES, ("appended", "conflict", "stale"))
        self.assertEqual(contract.ROLES, ("leader", "follower"))
        self.assertEqual(contract.ERRORS, ("malformed_request", "malformed_reply", "capacity", "committed_conflict", "not_leader"))
        self.assertEqual(Entry._fields, ("term", "command"))
        self.assertEqual(contract.Append._fields, ("term", "leader", "prev_log_index", "prev_log_term", "entries", "leader_commit"))
        self.assertEqual(contract.Reply._fields, ("status", "term", "match_index", "conflict_index", "conflict_term"))
        self.assertEqual(ContractError("capacity").code, "capacity")
        self.assertEqual(contract.error_reply("capacity"), {"error": "capacity"})
        for name in ("a", "z9", "a-b", "a_b", "a" * 32):
            self.assertTrue(contract.valid_name(name), name)
        for name in ("", "A", "1a", "-a", "a.b", "a b", "a" * 33, "a\n", None, 1, True, b"a", Text("abc")):
            self.assertFalse(contract.valid_name(name), name)
        for command in ("a=", "a=0", "a_b=C".lower(), "a" * 16 + "=" + "z" * 32):
            self.assertTrue(contract.valid_command(command), command)
        for command in ("", "a", "=x", "A=x", "a-b=x", "a=x-y", "a" * 17 + "=x", "a=" + "x" * 33,
                        "a=x\n", None, 1, True, Text("a=x")):
            self.assertFalse(contract.valid_command(command), command)
        self.assertTrue(contract.valid_term(1) and contract.valid_term(2**31))
        for value in (0, -1, 2**31 + 1, True, False, 1.0, None, "1"):
            self.assertFalse(contract.valid_term(value), value)

    def test_append_round_trips(self):
        wire = {"term": 3, "leader": "n1", "prev_log_index": 1, "prev_log_term": 1,
                "entries": [[2, "x=1"]], "leader_commit": 1}
        encoded = contract.encode_append(3, "n1", 1, 1, (Entry(2, "x=1"),), 1)
        self.assertEqual(encoded, wire)
        decoded = contract.decode_append(wire)
        self.assertEqual(decoded, contract.Append(3, "n1", 1, 1, (Entry(2, "x=1"),), 1))
        self.assertIs(type(decoded), contract.Append)
        self.assertIs(type(decoded.entries), tuple)
        self.assertIs(type(decoded.entries[0]), Entry)
        other = contract.encode_append(1, "n2", 0, 0, [(1, "a=1"), [1, "b=2"]], 0)
        self.assertEqual(other["entries"], [[1, "a=1"], [1, "b=2"]])
        encoded["entries"][0][1] = "x=9"
        self.assertEqual(contract.encode_append(3, "n1", 1, 1, [(2, "x=1")], 1), wire)

    def test_append_malformed_and_invalid(self):
        base = contract.encode_append(3, "n1", 1, 1, [(2, "x=1")], 1)
        malformed = [None, [], {}, {**base, "extra": 1}, {**base, "term": True}, {**base, "prev_log_term": 4},
                     {**base, "prev_log_term": 0}, {**base, "prev_log_index": 0, "prev_log_term": 1},
                     {**base, "entries": [[2, "x=1"], [1, "y=2"]]}, {**base, "entries": [[4, "x=1"]]},
                     {**base, "entries": ((2, "x=1"),)}, {**base, "entries": [(2, "x=1")]},
                     {**base, "entries": [[1, "x=1"]] * 65},
                     {**base, "prev_log_index": 4096, "prev_log_term": 3, "entries": [[3, "x=1"]]},
                     {**base, "entries": [[2, "bad command"]]}, {**base, "leader": Text("n1")},
                     {**base, "leader_commit": True}, {key: value for key, value in base.items() if key != "term"}]
        for value in malformed:
            with self.subTest(request=value):
                refused(self, "malformed_request", contract.decode_append, value)
        invalid(self, [(contract.encode_append, args) for args in
                       ((0, "n1", 0, 0, [], 0), (1, Text("n1"), 0, 0, [], 0), (1, "n1", 1, 0, [], 0),
                        (1, "n1", 0, 1, [], 0), (2, "n1", 0, 0, [(1, "x=1"), (2, "y=2")], True),
                        (2, "n1", 0, 0, [(2, "x=1"), (1, "y=2")], 0), (2, "n1", 0, 0, [(3, "x=1")], 0),
                        (1, "n1", 0, 0, [(1, "bad")], 0), (1, "n1", 0, 0, [[1, "x=1"]] * 65, 0),
                        (1, "n1", 4095, 1, [(1, "x=1"), (1, "y=2")], 0))])

    def test_reply_codecs_and_errors(self):
        appended = {"status": "appended", "term": 3, "match_index": 2}
        conflict = {"status": "conflict", "term": 3, "conflict_index": 1, "conflict_term": 2}
        stale = {"status": "stale", "term": 3}
        self.assertEqual(contract.encode_appended(3, 2), appended)
        self.assertEqual(contract.encode_conflict(3, 1, 2), conflict)
        self.assertEqual(contract.encode_stale(3), stale)
        self.assertEqual(contract.decode_reply(appended), contract.Reply("appended", 3, 2, None, None))
        self.assertEqual(contract.decode_reply(conflict), contract.Reply("conflict", 3, None, 1, 2))
        self.assertEqual(contract.decode_reply(stale), contract.Reply("stale", 3, None, None, None))
        bad = [None, [], {}, {"error": "capacity"}, {**conflict, "conflict_term": 4},
               {**conflict, "conflict_index": 0}, {**appended, "term": True}, {**appended, "extra": 1},
               {"status": Text("stale"), "term": 3}, {"status": "other", "term": 3}]
        for value in bad:
            with self.subTest(reply=value):
                refused(self, "malformed_reply", contract.decode_reply, value)
        invalid(self, [(contract.encode_appended, (0, 0)), (contract.encode_appended, (1, True)),
                       (contract.encode_conflict, (2, 0, 0)), (contract.encode_conflict, (2, 1, 3)),
                       (contract.encode_stale, (True,))])
        for code in contract.ERRORS:
            self.assertEqual(contract.decode_error({"error": code}), code)
        for value in (None, [], {}, {"error": "other"}, {"error": Text("capacity")}, {"error": "capacity", "extra": 1}):
            with self.subTest(reply=value):
                refused(self, "malformed_reply", contract.decode_error, value)


class LeaderTest(unittest.TestCase):
    def test_constructor_and_propose_request(self):
        node = leader.Leader("n1", 2, ["n3", "n2"], [(1, "a=1")])
        initial = {"term": 2, "role": "leader", "log": [[1, "a=1"]], "commit_index": 0,
                   "next_index": {"n2": 2, "n3": 2}, "match_index": {"n2": 0, "n3": 0}}
        self.assertEqual(node.snapshot(), initial)
        self.assertEqual(node.propose("b=2"), 2)
        self.assertEqual(node.request_for("n2"), {"term": 2, "leader": "n1", "prev_log_index": 1,
                         "prev_log_term": 1, "entries": [[2, "b=2"]], "leader_commit": 0})
        detached = node.snapshot()
        detached["log"].clear()
        detached["next_index"].clear()
        self.assertEqual(len(node.snapshot()["log"]), 2)
        invalid(self, [(node.request_for, ("n1",)), (node.request_for, (Text("n2"),)), (node.on_reply, ("n4", {})),
                       (node.propose, ("bad",)), (node.propose, (Text("a=1"),))])
        cases = [("N1", 1, ["n2"]), ("n1", True, ["n2"]), ("n1", 1, []), ("n1", 1, ["n1"]),
                 ("n1", 1, ["n2", "n2"]), ("n1", 1, [f"n{i}" for i in range(2, 10)]),
                 ("n1", 1, [Text("n2")]), ("n1", 1, ["n2"], {}), ("n1", 1, ["n2"], [(0, "a=1")]),
                 ("n1", 1, ["n2"], [(2, "a=1")]), ("n1", 2, ["n2"], [(2, "a=1"), (1, "b=2")]),
                 ("n1", 1, ["n2"], [(1, "bad")]), ("n1", 1, ["n2"], [(1, "a=1")], True),
                 ("n1", 1, ["n2"], [(1, "a=1")], -1), ("n1", 1, ["n2"], [], 1)]
        invalid(self, [(leader.Leader, args) for args in cases])

    def test_batches_are_capped(self):
        log = [(1, f"k={i}") for i in range(65)]
        node = leader.Leader("n1", 1, ["n2", "n3"], log)
        node.on_reply("n2", contract.encode_conflict(1, 1, 0))
        request = node.request_for("n2")
        self.assertEqual((request["prev_log_index"], len(request["entries"])), (0, 64))
        self.assertEqual(request["entries"][-1], [1, "k=63"])
        node.on_reply("n2", contract.encode_appended(1, 64))
        request = node.request_for("n2")
        self.assertEqual((request["prev_log_index"], request["prev_log_term"], request["entries"]),
                         (64, 1, [[1, "k=64"]]))
        self.assertEqual(node.snapshot()["commit_index"], 64)

    def test_current_term_commit_and_monotonic_replies(self):
        node = leader.Leader("n1", 3, ["n2", "n3"], [(1, "a=1"), (2, "b=2")])
        node.on_reply("n2", contract.encode_appended(3, 2))
        self.assertEqual(node.snapshot()["commit_index"], 0)
        self.assertEqual(node.propose("c=3"), 3)
        node.on_reply("n2", contract.encode_appended(3, 3))
        self.assertEqual(node.snapshot()["commit_index"], 3)
        node.on_reply("n2", contract.encode_appended(3, 1))
        snap = node.snapshot()
        self.assertEqual((snap["match_index"]["n2"], snap["next_index"]["n2"], snap["commit_index"]), (3, 4, 3))
        node.on_reply("n3", contract.encode_appended(3, 2))
        self.assertEqual(node.snapshot()["commit_index"], 3)

    def test_conflict_backtracking(self):
        log = [(1, "a=1"), (1, "b=2"), (2, "c=3"), (2, "d=4"), (3, "e=5")]
        node = leader.Leader("n1", 4, ["n2"], log)
        node.on_reply("n2", contract.encode_conflict(4, 3, 2))
        self.assertEqual(node.snapshot()["next_index"]["n2"], 5)
        node = leader.Leader("n1", 4, ["n2"], log)
        node.on_reply("n2", contract.encode_conflict(4, 2, 4))
        self.assertEqual(node.snapshot()["next_index"]["n2"], 2)
        node.on_reply("n2", contract.encode_conflict(4, 1, 0))
        self.assertEqual(node.snapshot()["next_index"]["n2"], 1)
        node = leader.Leader("n1", 4, ["n2"], log)
        node.on_reply("n2", contract.encode_appended(4, 4))
        node.on_reply("n2", contract.encode_conflict(4, 1, 0))
        snap = node.snapshot()
        self.assertEqual((snap["match_index"]["n2"], snap["next_index"]["n2"]), (4, 5))

    def test_step_down_bad_replies_and_atomic_errors(self):
        node = leader.Leader("n1", 2, ["n2"], [(2, "a=1")])
        before = node.snapshot()
        node.on_reply("n2", contract.encode_appended(1, 1))
        self.assertEqual(node.snapshot(), before)
        bad = [contract.encode_stale(2), contract.encode_appended(2, 2), None, [], "reply",
               {"status": "bad"}, {"error": "bad"}, {"error": "capacity", "extra": 1}]
        for reply in bad:
            with self.subTest(reply=reply), self.assertRaises(RuntimeError):
                node.on_reply("n2", reply)
            self.assertEqual(node.snapshot(), before)
        refused(self, "committed_conflict", node.on_reply, "n2", {"error": "committed_conflict"})
        self.assertEqual(node.snapshot(), before)
        node.on_reply("n2", contract.encode_appended(3, 0))
        snap = node.snapshot()
        self.assertEqual((snap["term"], snap["role"], snap["log"], snap["commit_index"]), (3, "follower", [[2, "a=1"]], 0))
        refused(self, "not_leader", node.propose, "b=2")
        refused(self, "not_leader", node.request_for, "n2")
        node.on_reply("n2", contract.encode_appended(2, 1))
        self.assertEqual(node.snapshot(), snap)

    def test_capacity(self):
        node = leader.Leader("n1", 1, ["n2"], [(1, "x=1")] * 4096, 4096)
        before = node.snapshot()
        refused(self, "capacity", node.propose, "y=2")
        self.assertEqual(node.snapshot(), before)


class FollowerTest(unittest.TestCase):
    def test_stale_short_log_and_prev_term_conflict(self):
        node = follower.Follower("n2")
        request = contract.encode_append(3, "n1", 0, 0, [(2, "a=1"), (2, "b=2"), (3, "c=3")], 0)
        self.assertEqual(node.handle(request), {"status": "appended", "term": 3, "match_index": 3})
        before = node.snapshot()
        self.assertEqual(node.handle(contract.encode_append(2, "n1", 0, 0, [], 0)), {"status": "stale", "term": 3})
        self.assertEqual(node.snapshot(), before)
        short = contract.encode_append(4, "n4", 5, 3, [], 0)
        self.assertEqual(node.handle(short), {"status": "conflict", "term": 4, "conflict_index": 4, "conflict_term": 0})
        mismatch = contract.encode_append(4, "n4", 2, 1, [], 0)
        self.assertEqual(node.handle(mismatch), {"status": "conflict", "term": 4, "conflict_index": 1, "conflict_term": 2})
        self.assertEqual(node.snapshot()["log"], [[2, "a=1"], [2, "b=2"], [3, "c=3"]])

    def test_duplicates_reordering_and_truncation(self):
        node = follower.Follower("n2")
        original = contract.encode_append(3, "n1", 0, 0, [(1, "a=1"), (2, "b=2"), (2, "c=3")], 0)
        node.handle(original)
        before = node.snapshot()
        self.assertEqual(node.handle(original), {"status": "appended", "term": 3, "match_index": 3})
        self.assertEqual(node.snapshot(), before)
        reordered = contract.encode_append(3, "n1", 1, 1, [(2, "b=2")], 0)
        self.assertEqual(node.handle(reordered), {"status": "appended", "term": 3, "match_index": 2})
        self.assertEqual(len(node.snapshot()["log"]), 3)
        replacement = contract.encode_append(4, "n1", 1, 1, [(3, "x=3"), (3, "y=4")], 0)
        self.assertEqual(node.handle(replacement), {"status": "appended", "term": 4, "match_index": 3})
        self.assertEqual(node.snapshot()["log"], [[1, "a=1"], [3, "x=3"], [3, "y=4"]])

    def test_commit_and_apply(self):
        node = follower.Follower("n2")
        request = contract.encode_append(2, "n1", 0, 0, [(1, "a=1"), (1, "b=2"), (2, "a=")], 2)
        self.assertEqual(node.handle(request)["match_index"], 3)
        self.assertEqual(node.snapshot()["commit_index"], 2)
        self.assertEqual(node.apply(), 2)
        self.assertEqual(node.apply(), 0)
        self.assertEqual(node.snapshot()["state"], {"a": "1", "b": "2"})
        self.assertEqual(node.handle(contract.encode_append(2, "n1", 0, 0,
                         [(1, "a=1"), (1, "b=2"), (2, "a=")], 3))["match_index"], 3)
        self.assertEqual(node.apply(), 1)
        self.assertEqual(node.snapshot(), {"term": 2, "leader": "n1", "log": [[1, "a=1"], [1, "b=2"], [2, "a="]],
                                          "commit_index": 3, "last_applied": 3, "state": {"b": "2"}})
        node.handle(contract.encode_append(2, "n1", 1, 1, [], 0))
        self.assertEqual(node.snapshot()["commit_index"], 3)

    def test_committed_conflicts_change_nothing(self):
        node = follower.Follower("n2")
        node.handle(contract.encode_append(3, "n1", 0, 0, [(2, "a=1"), (2, "b=2"), (3, "c=3")], 2))
        before = node.snapshot()
        requests = [contract.encode_append(4, "n4", 2, 1, [], 0),
                    contract.encode_append(4, "n4", 1, 2, [(4, "z=4")], 0)]
        for request in requests:
            with self.subTest(request=request):
                self.assertEqual(node.handle(request), {"error": "committed_conflict"})
                self.assertEqual(node.snapshot(), before)

    def test_garbage_and_constructor_validation(self):
        node = follower.Follower("n2")
        before = node.snapshot()
        base = contract.encode_append(1, "n1", 0, 0, [], 0)
        garbage = [None, [], "request", Text("request"), {}, {**base, "extra": 1}, {**base, "leader": Text("n1")}]
        for request in garbage:
            with self.subTest(request=request):
                self.assertEqual(node.handle(request), {"error": "malformed_request"})
                self.assertEqual(node.snapshot(), before)
        invalid(self, [(follower.Follower, (value,)) for value in ("", "N1", None, 1, True, Text("n2"))])


class Cluster:
    def __init__(self, seed, size):
        self.rng = random.Random(seed)
        self.seed = seed
        self.names = [f"n{i}" for i in range(1, size + 1)]
        self.nodes = {name: follower.Follower(name) for name in self.names}
        self.leaders = {}
        self.leader_commits = {}
        self.committed = {}
        self.previous = dict.fromkeys(self.names, 0)
        self.queue = []

    def mirror(self, name, current):
        if self.leaders.get(name) is not current:
            return
        snap = current.snapshot()
        if snap["role"] != "leader":
            return
        node = self.nodes[name]
        if node.snapshot()["term"] > snap["term"]:
            del self.leaders[name]
            return
        if snap["log"]:
            request = contract.encode_append(snap["term"], name, 0, 0, snap["log"], snap["commit_index"])
            reply = node.handle(request)
            assert reply == contract.encode_appended(snap["term"], len(snap["log"])), (name, reply)

    def elect(self):
        voters = self.rng.sample(self.names, len(self.names) // 2 + 1)
        def freshness(name):
            log = self.nodes[name].snapshot()["log"]
            return (log[-1][0] if log else 0, len(log))
        candidate = max(voters, key=freshness)
        snap = self.nodes[candidate].snapshot()
        terms = [node.snapshot()["term"] for node in self.nodes.values()]
        terms += [current.snapshot()["term"] for current in self.leaders.values()]
        others = [name for name in self.names if name != candidate]
        current = leader.Leader(candidate, max(terms) + 1, others, snap["log"], snap["commit_index"])
        self.leaders[candidate] = current
        self.leader_commits[current] = snap["commit_index"]
        for voter in voters:
            if voter != candidate:
                reply = self.nodes[voter].handle(current.request_for(voter))
                assert "error" not in reply, reply
                current.on_reply(voter, reply)
        self.mirror(candidate, current)

    def deliver(self, message):
        kind, name, current, peer, value = message
        if kind == "req":
            reply = self.nodes[peer].handle(value)
            assert "error" not in reply, reply
            self.queue.append(("rep", name, current, peer, reply))
        else:
            current.on_reply(peer, value)
            self.mirror(name, current)

    def record(self, snap):
        for index in range(1, snap["commit_index"] + 1):
            entry = snap["log"][index - 1]
            if index in self.committed:
                assert self.committed[index] == entry, (index, self.committed[index], entry)
            else:
                self.committed[index] = entry

    def check_nodes(self, snaps):
        for name, snap in snaps.items():
            assert snap["commit_index"] >= self.previous[name]
            self.previous[name] = snap["commit_index"]
            assert snap["last_applied"] <= snap["commit_index"]
            assert snap["state"] == folded(snap["log"], snap["last_applied"])
            self.record(snap)
        for left in self.names:
            for right in self.names:
                common = min(snaps[left]["commit_index"], snaps[right]["commit_index"])
                assert snaps[left]["log"][:common] == snaps[right]["log"][:common]

    def check_leaders(self):
        active = []
        for name, current in self.leaders.items():
            snap = current.snapshot()
            self.record(snap)
            assert snap["commit_index"] >= self.leader_commits[current]
            self.leader_commits[current] = snap["commit_index"]
            if snap["role"] == "leader":
                active.append(snap)
        if active:
            newest = max(active, key=lambda snap: snap["term"])
            for index, entry in self.committed.items():
                assert newest["log"][index - 1] == entry, (index, entry, newest)

    def step(self, number):
        roll = self.rng.random()
        if roll < 0.04:
            self.elect()
        elif roll < 0.25 and self.leaders:
            name, current = self.rng.choice(list(self.leaders.items()))
            snap = current.snapshot()
            if snap["role"] == "leader" and len(snap["log"]) < 60:
                current.propose(f"k{number % 4}=v{self.seed}_{number}")
                self.mirror(name, current)
        elif roll < 0.6 and self.leaders:
            name, current = self.rng.choice(list(self.leaders.items()))
            if current.snapshot()["role"] == "leader":
                peer = self.rng.choice(sorted(current.snapshot()["next_index"]))
                self.queue.append(("req", name, current, peer, current.request_for(peer)))
        elif self.queue:
            index = self.rng.randrange(len(self.queue))
            message = self.queue[index]
            if self.rng.random() >= 0.2:
                self.queue.pop(index)
            if self.rng.random() >= 0.1:
                self.deliver(message)
        for name, current in list(self.leaders.items()):
            self.mirror(name, current)
        for node in self.nodes.values():
            node.apply()
        snaps = {name: node.snapshot() for name, node in self.nodes.items()}
        self.check_nodes(snaps)
        self.check_leaders()

    def run(self, steps):
        for number in range(steps):
            self.step(number)


class SimulationTest(unittest.TestCase):
    def test_seeded_clusters_with_drop_duplicate_and_reorder(self):
        for seed in range(24):
            with self.subTest(seed=seed):
                Cluster(seed, 5 if seed % 2 else 3).run(240)


if __name__ == "__main__":
    unittest.main()
'''
