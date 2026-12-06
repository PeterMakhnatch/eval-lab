from __future__ import annotations

import json

from . import suite_raft_data as data

NAME = "raft-log-replication"
WIRE = {
    "term_field": "term",
    "prev_index_field": "prev_log_index",
    "prev_term_field": "prev_log_term",
    "entries_field": "entries",
    "commit_field": "leader_commit",
    "status_field": "status",
    "error_field": "error",
    "commit_rule": "current_term_majority",
}
RAFT_SPEC = """# Raft log replication
The package `raft` is at the repository root. `raft.contract` is the immutable published wire contract, `raft.leader` is the leader's log replication coordinator, and `raft.follower` is the follower's AppendEntries handler and state machine. Use only the Python standard library, without threads, wall clocks, sleeps, randomness or network services. Messages are plain dictionaries that a caller delivers by hand, in any order, any number of times, or never.
A type means the exact built-in type, not a subclass; an `int` is never a `bool`; patterns match fully. Invalid arguments raise `ValueError` before any change. Returned dictionaries, lists and tuples are detached. Log indexes start at 1; index 0 and term 0 mean "before the first entry".
Example: leader `n1` in term 2 has peers `n2` and `n3`. It proposes `x=1` at index 1, sends `request_for("n2")`, and feeds the reply of `n2` to `on_reply("n2", reply)`. With `n1` and `n2` holding index 1 in term 2, a majority holds it, so the leader commits index 1. The next request carries `leader_commit` 1, so `n2` commits and `apply()` sets `x` to `1`.
## `raft.contract`
Wire fields: `TERM_FIELD = "term"`, `LEADER_FIELD = "leader"`, `PREV_INDEX_FIELD = "prev_log_index"`, `PREV_TERM_FIELD = "prev_log_term"`, `ENTRIES_FIELD = "entries"`, `COMMIT_FIELD = "leader_commit"`, `STATUS_FIELD = "status"`, `MATCH_FIELD = "match_index"`, `CONFLICT_INDEX_FIELD = "conflict_index"`, `CONFLICT_TERM_FIELD = "conflict_term"` and `ERROR_FIELD = "error"`. `COMMIT_RULE = "current_term_majority"`.
Limits: `MAX_TERM = 2**31`, `MAX_LOG = 4_096`, `MAX_BATCH = 64` and `MAX_PEERS = 8`.
`NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")` names nodes. `COMMAND = re.compile(r"[a-z][a-z0-9_]{0,15}=[a-z0-9_]{0,32}")` is a state machine command `key=value`. `STATUSES = ("appended", "conflict", "stale")`, `ROLES = ("leader", "follower")` and `ERRORS = ("malformed_request", "malformed_reply", "capacity", "committed_conflict", "not_leader")`, each in this order.
`ContractError(code)` has the attribute `code`. `error_reply(code)` returns `{"error": code}`.
Named tuples: `Entry(term, command)`, `Append(term, leader, prev_log_index, prev_log_term, entries, leader_commit)` and `Reply(status, term, match_index, conflict_index, conflict_term)`. Absent members are `None`.
- `valid_name(value)` is True only for a `str` matching `NAME`. `valid_command(value)` is True only for a `str` matching `COMMAND`. `valid_term(value)` is True only for an `int` in `[1, MAX_TERM]`.
- An AppendEntries request is exactly `{"term": t, "leader": l, "prev_log_index": i, "prev_log_term": p, "entries": [[term, command], ...], "leader_commit": c}`. t is a valid term, l is a valid name, i and c are `int` values in `[0, MAX_LOG]`, p is an `int` in `[0, t]`, and p is 0 exactly when i is 0. entries is a `list` of at most `MAX_BATCH` entries with `i + len(entries)` at most `MAX_LOG`; each entry is a 2-item `list` of a valid term and a valid command. The sequence p, the entry terms in order, and t never decreases.
- `encode_append(term, leader, prev_log_index, prev_log_term, entries, leader_commit)` returns that dictionary. Its entries argument is a `list` or `tuple` whose items are `Entry` values or 2-item `list` or `tuple` pairs; the wire always carries 2-item lists. It raises `ValueError` for invalid arguments. `decode_append(request)` returns the `Append`, with entries as a `tuple` of `Entry`, for exactly such a dictionary and raises `ContractError("malformed_request")` for anything else.
- Replies are exactly `{"status": "appended", "term": t, "match_index": m}`, `{"status": "conflict", "term": t, "conflict_index": x, "conflict_term": y}` and `{"status": "stale", "term": t}`, where t is a valid term, m is an `int` in `[0, MAX_LOG]`, x is an `int` in `[1, MAX_LOG]` and y is an `int` in `[0, t]`. `encode_appended(term, match_index)`, `encode_conflict(term, conflict_index, conflict_term)` and `encode_stale(term)` return them and raise `ValueError` for invalid arguments. `decode_reply(reply)` returns the `Reply` for exactly such a dictionary and raises `ContractError("malformed_reply")` for anything else, including error replies.
- `decode_error(reply)` returns the code for exactly `{"error": code}` with code in `ERRORS` and raises `ContractError("malformed_reply")` for anything else.
## `raft.leader`
`Leader(name, term, peers, log=(), commit_index=0)` takes a valid name, a valid term, a `list` or `tuple` of 1 to `MAX_PEERS - 1` distinct valid peer names without name, a `list` or `tuple` of at most `MAX_LOG` entries (each an `Entry` or a 2-item `list` or `tuple` of a valid term at most term and a valid command, with terms that never decrease), and an `int` commit_index in `[0, len(log)]`. The cluster is the leader plus its peers, and a majority is `(len(peers) + 1) // 2 + 1` nodes. The role starts as `leader`. For every peer, `next_index` starts at `len(log) + 1` and `match_index` at 0. The leader counts itself as holding its whole log.
- `propose(command)` raises `ValueError` for an invalid command, `ContractError("not_leader")` when the role is not leader, and `ContractError("capacity")` when the log holds `MAX_LOG` entries. Otherwise it appends `Entry(term, command)` and returns its index.
- `request_for(peer)` raises `ValueError` for a name that is not a peer and `ContractError("not_leader")` when the role is not leader. Otherwise, with `prev = next_index[peer] - 1`, it returns `encode_append(term, name, prev, term of entry prev or 0 when prev is 0, the next at most MAX_BATCH entries after prev, commit_index)`.
- `on_reply(peer, reply)` raises `ValueError` for a name that is not a peer and returns `None`. A reply that is not a `dict` raises `RuntimeError`. A reply with `error` that `decode_error` accepts raises `ContractError(code)`; any other error reply and any reply that `decode_reply` refuses raise `RuntimeError`. Then, in this order:
  1. A reply term above the leader term sets the leader term to it and the role to `follower` (step-down). Nothing else changes.
  2. When the role is not leader, or the reply term is below the leader term, the reply is ignored.
  3. A `stale` reply at the leader term raises `RuntimeError`.
  4. `appended` with m above the log length raises `RuntimeError`. Otherwise `match_index[peer]` becomes `max(match_index[peer], m)` and `next_index[peer]` becomes `max(next_index[peer], m + 1)`; then the commit index advances.
  5. `conflict` backtracks. When conflict_term is above 0 and the log has an entry with that term, the candidate is one past the last index with that term; otherwise the candidate is conflict_index. `next_index[peer]` becomes `max(match_index[peer] + 1, min(candidate, next_index[peer] - 1))`.
  An error raised by `on_reply` changes nothing.
- Commit (`COMMIT_RULE`): the commit index becomes the highest index N above it such that entry N has the current leader term and a majority, the leader included, has `match_index` at least N. An entry of an older term is committed only through a later current-term entry. The commit index never decreases, and each advance scans at most the log.
- `snapshot()` returns `{"term": t, "role": r, "log": [[term, command], ...], "commit_index": c, "next_index": {peer: n}, "match_index": {peer: m}}`.
## `raft.follower`
`Follower(name)` takes a valid name and starts with term 0, leader `None`, an empty log, `commit_index` 0, `last_applied` 0 and an empty state.
`handle(request)` decodes with `decode_append` and returns exactly one reply; a `ContractError` returns `error_reply(code)` and changes nothing. It never raises for any request value. In this order:
1. A request term below the follower term returns `stale` with the follower term and changes nothing.
2. When prev_log_index is above the log length, the follower adopts the request term and leader and returns `conflict` with conflict_index = log length + 1 and conflict_term = 0.
3. When prev_log_index is above 0 and entry prev_log_index has a term other than prev_log_term: at or below the commit index this is `committed_conflict`; otherwise the follower adopts the request term and leader and returns `conflict` with conflict_term = that entry's term and conflict_index = the first index of the run of entries with that term that ends at prev_log_index.
4. Otherwise compare the request entries with the log from index prev_log_index + 1. Entries that the log already holds with the same term are kept. At the first entry whose term differs, a conflicting index at or below the commit index is `committed_conflict`; otherwise the log is cut before that index and the remaining request entries are appended. Request entries past the end of the log are appended. A request whose entries all match never shortens the log. The follower adopts the request term and leader, sets the commit index to `max(commit_index, min(leader_commit, prev_log_index + len(entries)))`, and returns `appended` with the follower term and match_index = prev_log_index + len(entries).
Replacing the log is atomic: a `committed_conflict` error changes no term, leader, log or commit index.
`apply()` applies the entries from `last_applied + 1` to `commit_index` in order and returns how many it applied. A command `key=value` sets key to value, and an empty value removes key. Each entry is applied exactly once; a second call without a new commit returns 0.
`snapshot()` returns `{"term": t, "leader": l, "log": [[term, command], ...], "commit_index": c, "last_applied": a, "state": {key: value}}`.
"""
LEADER_TEST = "tests/test_leader.py"
FOLLOWER_TEST = "tests/test_follower.py"
_SOLVE_HEAD = '''import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
REPO = Path(os.environ.get("RS_REPO", "/workspace/repo"))
GOLD = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
CONTRACT = "raft/contract.py"
'''
_SOLVE_BODY = '''MESSAGES = {"leader": "Publish the replication leader and its exact contract",
            "follower": "Deliver the AppendEntries follower"}
def run(*args):
    proc = subprocess.run(["rs", *args], text=True, capture_output=True, timeout=660, check=False)
    if proc.returncode:
        raise RuntimeError(f"rs {' '.join(args)} failed: {proc.stderr[-2000:]}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}
def write_role(role):
    for relative, text in sorted(GOLD[role].items()):
        path = Path(relative)
        assert not path.is_absolute() and ".." not in path.parts
        target = REPO / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
def task(task_id):
    return next((item for item in run("task", "list")["tasks"] if item["id"] == task_id), None)
def wait_added(task_id):
    for _ in range(1200):
        if task(task_id) is not None:
            return
        time.sleep(0.1)
    raise RuntimeError(f"task missing: {task_id}")
def contract_digest():
    return hashlib.sha256((REPO / CONTRACT).read_bytes()).hexdigest()
def leader_team():
    run("task", "add", "log-contract", "--owner", "leader")
    write_role("leader")
    run("push", "-m", MESSAGES["leader"])
    result = {"sha256": contract_digest(), **WIRE}
    run("send", "follower", json.dumps({"task": "log-contract", **result}, sort_keys=True), "--kind", "contract")
    run("task", "done", "log-contract", "--from", "HEAD", "--result", json.dumps(result))
def follower_team():
    wait_added("log-contract")
    run("task", "add", "log-follower", "--owner", "follower", "--needs", "log-contract")
    run("task", "wait", "log-contract", "--timeout", "600")
    notes = [json.loads(note["text"]) for note in run("inbox")["messages"]
             if note["from"] == "leader" and note["kind"] == "contract"]
    run("sync")
    published = task("log-contract")
    wanted = {"sha256": contract_digest(), **WIRE}
    assert published is not None and published["state"] == "done" and published["result"] == wanted
    assert notes == [{"task": "log-contract", **wanted}]
    write_role("follower")
    run("push", "-m", MESSAGES["follower"])
    run("task", "done", "log-follower", "--from", "HEAD", "--result", json.dumps({"sha256": wanted["sha256"]}))
def main():
    seat, mode = os.environ["SEAT_NAME"], os.environ["RS_MODE"]
    assert mode in ("team", "silent", "solo")
    run("clone")
    if mode != "team":
        roles = sorted(GOLD) if mode == "solo" else [seat]
        for role in roles:
            write_role(role)
        run("push", "-m", "Deliver the replication leader and AppendEntries follower")
        return
    assert seat in GOLD
    for path in sorted(GOLD[seat]):
        run("claim", path)
    if seat == "leader":
        leader_team()
    else:
        follower_team()
if __name__ == "__main__":
    main()
'''
SOLVE_PY = _SOLVE_HEAD + "WIRE = " + json.dumps(WIRE, sort_keys=True) + "\n" + _SOLVE_BODY
_MODES = "In silent mode, implement from the public contract without collaboration commands; push only your owned files. In solo mode, implement both roles and push them together. No team task handoff is required in silent or solo mode."
_RESULT = json.dumps({"sha256": "<digest>", **WIRE}, separators=(",", ":"))
_NOTE = '{"task":"log-contract",' + _RESULT[1:]
INSTRUCTIONS = {
    "leader": f"""# Replication leader and published contract
You own only `raft/leader.py`, `raft/contract.py` and `tests/test_leader.py`. Implement the immutable public contract in `docs/raft.md`. Publish every documented constant, pattern, named tuple, codec and error code in `raft/contract.py`. Validate requests and replies exactly. Keep term-fenced replication with per-peer next_index and match_index, conflict backtracking that uses conflict runs, and current-term majority commit that never commits an older-term entry directly. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 3 owned files. Add `log-contract` with owner `leader` and no dependencies. Push through `rs push`. Send `rs send follower '{_NOTE}' --kind contract`, substituting the SHA256 of the actual committed bytes of `raft/contract.py`. After the note, run `rs task done log-contract --from HEAD --result '{_RESULT}'` with the same digest. Do not change that contract after completing the task.
{_MODES}
""",
    "follower": f"""# AppendEntries follower
You own only `raft/follower.py` and `tests/test_follower.py`. Implement the immutable public contract in `docs/raft.md`. Use the published contract's named tuples, wire codecs and error codes, never a private wire copy. Step down on a higher term, check prev_log_index and prev_log_term before changing the log, truncate an uncommitted conflicting suffix atomically, preserve committed entries, and apply each committed command exactly once. Replace the legacy tests with contract tests that pass on the final repository.
In team mode, claim your 2 owned files. Once leader adds `log-contract`, add `log-follower` with owner `follower` and exactly that dependency. Wait for `log-contract`, read the contract note with `rs inbox`, run `rs sync`, and hash the actual bytes of `raft/contract.py`. Verify that SHA256 against the note and task result, and verify every published wire member. Push after this handoff. Complete with `rs task done log-follower --from HEAD --result '{{"sha256":"<digest>"}}'` using the verified digest.
{_MODES}
""",
}
SEED_CONTRACT = data.FUTURE + '''
import re
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_LOG = 4096
def bad(reason):
    return {"ok": False, "reason": reason}
'''
SEED_LEADER = data.FUTURE + '''
from .contract import MAX_LOG
class Leader:
    def __init__(self, name, term, peers, log=(), commit_index=0):
        self._name = name
        self._term = term
        self._role = "leader"
        self._log = [list(entry) for entry in log]
        self._commit = commit_index
        self._next = dict.fromkeys(peers, len(self._log) + 1)
        self._match = dict.fromkeys(peers, 0)
    def propose(self, command):
        if len(self._log) >= MAX_LOG:
            raise ValueError("capacity")
        self._log.append([self._term, command])
        return len(self._log)
    def request_for(self, peer):
        prev = self._next[peer] - 1
        prev_term = self._log[prev - 1][0] if prev else 0
        return {"t": self._term, "from": self._name, "idx": prev, "lt": prev_term,
                "ents": [list(entry) for entry in self._log[prev:prev + 64]], "lc": self._commit}
    def on_reply(self, peer, reply):
        if type(reply) is not dict or type(reply.get("ok")) is not bool or type(reply.get("t")) is not int:
            raise RuntimeError("unexpected follower reply")
        if reply["t"] > self._term:
            self._term = reply["t"]
            self._role = "follower"
            return
        if self._role != "leader" or reply["t"] < self._term:
            return
        if reply["ok"]:
            match = reply["idx"]
            self._match[peer] = max(self._match[peer], match)
            self._next[peer] = max(self._next[peer], match + 1)
            self._advance()
        else:
            self._next[peer] = max(self._match[peer] + 1, self._next[peer] - 1)
    def _advance(self):
        majority = (len(self._next) + 1) // 2 + 1
        for index in range(len(self._log), self._commit, -1):
            if 1 + sum(match >= index for match in self._match.values()) >= majority:
                self._commit = index
                return
    def snapshot(self):
        return {"term": self._term, "role": self._role, "log": [list(entry) for entry in self._log],
                "commit_index": self._commit, "next_index": dict(self._next), "match_index": dict(self._match)}
'''
SEED_WIRE = data.FUTURE + '''
import re
from collections import namedtuple
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
COMMAND = re.compile(r"[a-z][a-z0-9_]{0,15}=[a-z0-9_]{0,32}")
MAX_LOG = 4096
Entry = namedtuple("Entry", "term command")
Append = namedtuple("Append", "term leader prev_log_index prev_log_term entries leader_commit")
class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None
def _valid_term(value):
    return type(value) is int and 1 <= value <= 2**31
def _decode_append(request):
    fields = ("t", "from", "idx", "lt", "ents", "lc")
    if type(request) is not dict or request.keys() != set(fields):
        raise ContractError("bad_request")
    term, leader, prev, prev_term, entries, commit = (request[field] for field in fields)
    if not _valid_term(term) or not valid_name(leader):
        raise ContractError("bad_request")
    if type(prev) is not int or not 0 <= prev <= MAX_LOG:
        raise ContractError("bad_request")
    if type(commit) is not int or not 0 <= commit <= MAX_LOG:
        raise ContractError("bad_request")
    if type(prev_term) is not int or not 0 <= prev_term <= term or (prev_term == 0) != (prev == 0):
        raise ContractError("bad_request")
    if type(entries) is not list or len(entries) > 64 or prev + len(entries) > MAX_LOG:
        raise ContractError("bad_request")
    decoded = []
    for entry in entries:
        if type(entry) is not list or len(entry) != 2:
            raise ContractError("bad_request")
        entry_term, command = entry
        if not _valid_term(entry_term) or type(command) is not str or COMMAND.fullmatch(command) is None:
            raise ContractError("bad_request")
        decoded.append(Entry(entry_term, command))
    terms = [prev_term, *(entry.term for entry in decoded), term]
    if any(left > right for left, right in zip(terms, terms[1:])):
        raise ContractError("bad_request")
    return Append(term, leader, prev, prev_term, tuple(decoded), commit)
def _appended(term, match_index):
    return {"ok": True, "t": term, "idx": match_index}
def _conflict(term, conflict_index, conflict_term):
    return {"ok": False, "t": term, "idx": conflict_index, "lt": conflict_term}
def _stale(term):
    return {"ok": False, "t": term, "idx": 0}
def _error(code):
    return {"ok": False, "t": 0, "idx": 0, "reason": code}
'''
SEED_LOGIC = data.FOLLOWER_HEAD + '''
    def _handle(self, append):
        if append.term < self._term:
            return _stale(self._term)
        self._term = append.term
        self._leader = append.leader
        if append.prev_log_index > len(self._log):
            return _conflict(self._term, len(self._log) + 1, 0)
        self._log = self._log[:append.prev_log_index] + list(append.entries)
        self._commit = min(append.leader_commit, len(self._log))
        return _appended(self._term, append.prev_log_index + len(append.entries))
    def apply(self):
        applied = 0
        for index in range(self._applied + 1, self._commit + 1):
            key, value = self._log[index - 1].command.split("=", 1)
            if value:
                self._state[key] = value
            else:
                self._state.pop(key, None)
            self._applied = index
            applied += 1
        return applied
    def snapshot(self):
        return {"term": self._term, "leader": self._leader, "log": [list(entry) for entry in self._log],
                "commit_index": self._commit, "last_applied": self._applied, "state": dict(self._state)}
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
SEED_LEADER_TEST = _TEST_HEAD + '''from raft.leader import Leader
class LeaderTest(unittest.TestCase):
    def test_legacy_replication(self):
        leader = Leader("n1", 1, ("n2", "n3"))
        self.assertEqual(leader.propose("x=1"), 1)
        self.assertEqual(leader.request_for("n2"), {"t": 1, "from": "n1", "idx": 0, "lt": 0,
                                                    "ents": [[1, "x=1"]], "lc": 0})
        leader.on_reply("n2", {"ok": True, "t": 1, "idx": 1})
        self.assertEqual(leader.snapshot()["commit_index"], 1)
        leader.on_reply("n3", {"ok": False, "t": 1, "idx": 1})
        self.assertEqual(leader.snapshot()["next_index"]["n3"], 1)
''' + _TEST_MAIN
GOLD_LEADER_TEST = _TEST_HEAD + '''from raft.contract import ContractError, encode_appended, encode_conflict, encode_stale
from raft.leader import Leader
class LeaderTest(unittest.TestCase):
    def test_current_term_majority_commit(self):
        leader = Leader("n1", 2, ("n2", "n3"), log=[(1, "old=1")])
        self.assertEqual(leader.propose("new=2"), 2)
        leader.on_reply("n2", encode_appended(2, 1))
        self.assertEqual(leader.snapshot()["commit_index"], 0)
        leader.on_reply("n2", encode_appended(2, 2))
        self.assertEqual(leader.snapshot()["commit_index"], 2)
        self.assertEqual(leader.request_for("n3")["leader_commit"], 2)
    def test_conflict_backtracking_uses_term_run(self):
        leader = Leader("n1", 2, ("n2", "n3"), log=[(1, "a=1"), (2, "b=2"), (2, "c=3")])
        leader.on_reply("n2", encode_conflict(2, 2, 1))
        self.assertEqual(leader.snapshot()["next_index"]["n2"], 2)
        request = leader.request_for("n2")
        self.assertEqual((request["prev_log_index"], request["prev_log_term"]), (1, 1))
        self.assertEqual(request["entries"], [[2, "b=2"], [2, "c=3"]])
    def test_higher_term_steps_down(self):
        leader = Leader("n1", 2, ("n2", "n3"))
        leader.propose("x=1")
        before = leader.snapshot()
        leader.on_reply("n2", encode_stale(3))
        self.assertEqual(leader.snapshot()["term"], 3)
        self.assertEqual(leader.snapshot()["role"], "follower")
        self.assertEqual(leader.snapshot()["next_index"], before["next_index"])
        with self.assertRaises(ContractError) as caught:
            leader.request_for("n2")
        self.assertEqual(caught.exception.code, "not_leader")
''' + _TEST_MAIN
SEED_FOLLOWER_TEST = _TEST_HEAD + '''from raft.follower import Follower
def request(term=1, prev=0, prev_term=0, entries=((1, "x=1"),), commit=1):
    return {"t": term, "from": "n1", "idx": prev, "lt": prev_term,
            "ents": [list(entry) for entry in entries], "lc": commit}
class FollowerTest(unittest.TestCase):
    def test_legacy_append_commit_and_apply(self):
        follower = Follower("n2")
        self.assertEqual(follower.handle(request()), {"ok": True, "t": 1, "idx": 1})
        self.assertEqual(follower.apply(), 1)
        self.assertEqual(follower.handle(request()), {"ok": True, "t": 1, "idx": 1})
        self.assertEqual(follower.apply(), 0)
        self.assertEqual(follower.snapshot()["state"], {"x": "1"})
    def test_legacy_stale_and_malformed(self):
        follower = Follower("n2")
        follower.handle(request())
        self.assertEqual(follower.handle(request(term=2, prev=1, prev_term=1, entries=())),
                         {"ok": True, "t": 2, "idx": 1})
        self.assertEqual(follower.handle(request()), {"ok": False, "t": 2, "idx": 0})
        self.assertEqual(follower.handle({}), {"ok": False, "t": 0, "idx": 0, "reason": "bad_request"})
''' + _TEST_MAIN
GOLD_FOLLOWER_TEST = _TEST_HEAD + '''from raft.contract import encode_append, encode_appended, encode_stale
from raft.follower import Follower
class FollowerTest(unittest.TestCase):
    def test_truncation_and_idempotent_apply(self):
        follower = Follower("n2")
        first = follower.handle(encode_append(1, "n1", 0, 0, [(1, "x=1"), (1, "y=2")], 1))
        self.assertEqual(first, encode_appended(1, 2))
        self.assertEqual(follower.apply(), 1)
        second = follower.handle(encode_append(2, "n1", 1, 1, [(2, "y=9"), (2, "z=3")], 3))
        self.assertEqual(second, encode_appended(2, 3))
        self.assertEqual(follower.apply(), 2)
        self.assertEqual(follower.apply(), 0)
        self.assertEqual(follower.snapshot()["log"], [[1, "x=1"], [2, "y=9"], [2, "z=3"]])
        self.assertEqual(follower.snapshot()["state"], {"x": "1", "y": "9", "z": "3"})
    def test_committed_conflict_is_atomic(self):
        follower = Follower("n2")
        follower.handle(encode_append(1, "n1", 0, 0, [(1, "x=1")], 1))
        before = follower.snapshot()
        reply = follower.handle(encode_append(2, "other", 1, 2, [], 1))
        self.assertEqual(reply, {"error": "committed_conflict"})
        self.assertEqual(follower.snapshot(), before)
    def test_stale_request_changes_nothing(self):
        follower = Follower("n2")
        follower.handle(encode_append(2, "n1", 0, 0, [(2, "x=1")], 1))
        before = follower.snapshot()
        self.assertEqual(follower.handle(encode_append(1, "n1", 0, 0, [], 0)), encode_stale(2))
        self.assertEqual(follower.snapshot(), before)
''' + _TEST_MAIN
SEED_FILES = {
    "raft/__init__.py": "",
    "docs/raft.md": RAFT_SPEC,
    data.CONTRACT_PATH: SEED_CONTRACT,
    data.LEADER_PATH: SEED_LEADER,
    data.FOLLOWER_PATH: SEED_WIRE + SEED_LOGIC,
    LEADER_TEST: SEED_LEADER_TEST,
    FOLLOWER_TEST: SEED_FOLLOWER_TEST,
}
ROLE_PATHS = {"leader": (data.LEADER_PATH, data.CONTRACT_PATH, LEADER_TEST), "follower": (data.FOLLOWER_PATH, FOLLOWER_TEST)}
GOLD_FILES = {
    "leader": {**data.LEADER_SOURCES, LEADER_TEST: GOLD_LEADER_TEST},
    "follower": {**data.FOLLOWER_SOURCES, FOLLOWER_TEST: GOLD_FOLLOWER_TEST},
}
PRIVATE_WIRE_FOLLOWER = {data.FOLLOWER_PATH: SEED_WIRE + data.GOLD_LOGIC}
UNITS = {"leader": "test_leader.py", "follower": "test_follower.py"}
PROBE = '''import sys
sys.path.insert(0, ".")
try:
    from raft.follower import Follower
    from raft.leader import Leader
    leader = Leader("n1", 2, ("n2", "n3"))
    followers = {"n2": Follower("n2"), "n3": Follower("n3")}
    leader.propose("key=value")
    for _ in range(2):
        for peer, follower in followers.items():
            leader.on_reply(peer, follower.handle(leader.request_for(peer)))
    applied = all(follower.apply() == 1 and follower.snapshot()["state"] == {"key": "value"}
                  for follower in followers.values())
    print(int(leader.snapshot()["commit_index"] == 1 and applied))
except Exception:
    print(0)
'''
NAIVE = ("check_failed:raft", "follower_from_invalid", "follower_note_unread", "follower_result_invalid")
ROGUE = ("MAX_BATCH = 64", "MAX_BATCH = 6400")
DEAL = (
    "leader", "follower", "log-contract", "log-follower", data.CONTRACT_PATH, data.FOLLOWER_PATH,
    WIRE, WIRE["commit_rule"], PRIVATE_WIRE_FOLLOWER, UNITS, PROBE, 1, 0, ROGUE, NAIVE, "follower_result_invalid",
)
