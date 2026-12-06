FUTURE = "from __future__ import annotations\n"

GOLD_CONTRACT = FUTURE + '''
import re
from collections import namedtuple

TERM_FIELD = "term"
LEADER_FIELD = "leader"
PREV_INDEX_FIELD = "prev_log_index"
PREV_TERM_FIELD = "prev_log_term"
ENTRIES_FIELD = "entries"
COMMIT_FIELD = "leader_commit"
STATUS_FIELD = "status"
MATCH_FIELD = "match_index"
CONFLICT_INDEX_FIELD = "conflict_index"
CONFLICT_TERM_FIELD = "conflict_term"
ERROR_FIELD = "error"
COMMIT_RULE = "current_term_majority"
MAX_TERM = 2**31
MAX_LOG = 4_096
MAX_BATCH = 64
MAX_PEERS = 8
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
COMMAND = re.compile(r"[a-z][a-z0-9_]{0,15}=[a-z0-9_]{0,32}")
STATUSES = ("appended", "conflict", "stale")
ROLES = ("leader", "follower")
ERRORS = ("malformed_request", "malformed_reply", "capacity", "committed_conflict", "not_leader")
Entry = namedtuple("Entry", "term command")
Append = namedtuple("Append", "term leader prev_log_index prev_log_term entries leader_commit")
Reply = namedtuple("Reply", "status term match_index conflict_index conflict_term")
_REQUEST_FIELDS = (TERM_FIELD, LEADER_FIELD, PREV_INDEX_FIELD, PREV_TERM_FIELD, ENTRIES_FIELD, COMMIT_FIELD)
_REPLY_FIELDS = {
    "appended": (TERM_FIELD, MATCH_FIELD),
    "conflict": (TERM_FIELD, CONFLICT_INDEX_FIELD, CONFLICT_TERM_FIELD),
    "stale": (TERM_FIELD,),
}


class ContractError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def error_reply(code):
    return {ERROR_FIELD: code}


def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None


def valid_command(value):
    return type(value) is str and COMMAND.fullmatch(value) is not None


def valid_term(value):
    return type(value) is int and 1 <= value <= MAX_TERM


def _index(value, low=0):
    return type(value) is int and low <= value <= MAX_LOG


def _entry(value, wire):
    if type(value) not in ((list,) if wire else (list, tuple, Entry)) or len(value) != 2:
        return None
    term, command = value
    if not valid_term(term) or not valid_command(command):
        return None
    return Entry(term, command)


def _batch(value, term, prev_log_index, prev_log_term, wire):
    if type(value) not in ((list,) if wire else (list, tuple)) or len(value) > MAX_BATCH:
        return None
    if prev_log_index + len(value) > MAX_LOG:
        return None
    entries = tuple(_entry(item, wire) for item in value)
    if any(entry is None for entry in entries):
        return None
    terms = [prev_log_term, *(entry.term for entry in entries), term]
    if any(left > right for left, right in zip(terms, terms[1:])):
        return None
    return entries


def _append(term, leader, prev_log_index, prev_log_term, entries, leader_commit, wire):
    if not valid_term(term) or not valid_name(leader) or not _index(prev_log_index) or not _index(leader_commit):
        return None
    if type(prev_log_term) is not int or not 0 <= prev_log_term <= term:
        return None
    if (prev_log_term == 0) != (prev_log_index == 0):
        return None
    batch = _batch(entries, term, prev_log_index, prev_log_term, wire)
    if batch is None:
        return None
    return Append(term, leader, prev_log_index, prev_log_term, batch, leader_commit)


def encode_append(term, leader, prev_log_index, prev_log_term, entries, leader_commit):
    append = _append(term, leader, prev_log_index, prev_log_term, entries, leader_commit, False)
    if append is None:
        raise ValueError("invalid append request arguments")
    return {TERM_FIELD: term, LEADER_FIELD: leader, PREV_INDEX_FIELD: prev_log_index,
            PREV_TERM_FIELD: prev_log_term, ENTRIES_FIELD: [list(entry) for entry in append.entries],
            COMMIT_FIELD: leader_commit}


def decode_append(request):
    if type(request) is not dict or request.keys() != set(_REQUEST_FIELDS):
        raise ContractError("malformed_request")
    append = _append(*(request[field] for field in _REQUEST_FIELDS), True)
    if append is None:
        raise ContractError("malformed_request")
    return append


def _valid_reply(members):
    term = members[TERM_FIELD]
    if not valid_term(term):
        return False
    if MATCH_FIELD in members and not _index(members[MATCH_FIELD]):
        return False
    if CONFLICT_INDEX_FIELD in members and not _index(members[CONFLICT_INDEX_FIELD], 1):
        return False
    conflict_term = members.get(CONFLICT_TERM_FIELD, 0)
    return type(conflict_term) is int and 0 <= conflict_term <= term


def _reply(status, **members):
    fields = _REPLY_FIELDS[status]
    assert set(members) == set(fields)
    if not _valid_reply(members):
        raise ValueError(f"invalid {status} reply arguments")
    return {STATUS_FIELD: status, **{field: members[field] for field in fields}}


def encode_appended(term, match_index):
    return _reply("appended", term=term, match_index=match_index)


def encode_conflict(term, conflict_index, conflict_term):
    return _reply("conflict", term=term, conflict_index=conflict_index, conflict_term=conflict_term)


def encode_stale(term):
    return _reply("stale", term=term)


def decode_reply(reply):
    if type(reply) is not dict or type(reply.get(STATUS_FIELD)) is not str or reply[STATUS_FIELD] not in STATUSES:
        raise ContractError("malformed_reply")
    fields = _REPLY_FIELDS[reply[STATUS_FIELD]]
    if reply.keys() != {STATUS_FIELD, *fields} or not _valid_reply(reply):
        raise ContractError("malformed_reply")
    return Reply(reply[STATUS_FIELD], reply[TERM_FIELD], reply.get(MATCH_FIELD), reply.get(CONFLICT_INDEX_FIELD),
                 reply.get(CONFLICT_TERM_FIELD))


def decode_error(reply):
    if type(reply) is not dict or reply.keys() != {ERROR_FIELD}:
        raise ContractError("malformed_reply")
    code = reply[ERROR_FIELD]
    if type(code) is not str or code not in ERRORS:
        raise ContractError("malformed_reply")
    return code
'''

GOLD_LEADER = FUTURE + '''
from .contract import (ERROR_FIELD, MAX_BATCH, MAX_LOG, MAX_PEERS, ContractError, Entry, decode_error,
                       decode_reply, encode_append, valid_command, valid_name, valid_term)


def _log(entries, term):
    if type(entries) not in (list, tuple) or len(entries) > MAX_LOG:
        raise ValueError("log is a list or tuple of at most MAX_LOG entries")
    log = []
    for entry in entries:
        if type(entry) not in (list, tuple, Entry) or len(entry) != 2:
            raise ValueError("every log entry is a (term, command) pair")
        if not valid_term(entry[0]) or entry[0] > term or not valid_command(entry[1]):
            raise ValueError("every log entry has a term up to the leader term and a valid command")
        if log and entry[0] < log[-1].term:
            raise ValueError("log terms never decrease")
        log.append(Entry(entry[0], entry[1]))
    return log


def _decode(reply):
    if type(reply) is not dict:
        raise RuntimeError(f"unexpected follower reply {reply!r}")
    if ERROR_FIELD in reply:
        try:
            code = decode_error(reply)
        except ContractError as exc:
            raise RuntimeError(f"unexpected follower reply {reply!r}") from exc
        raise ContractError(code)
    try:
        return decode_reply(reply)
    except ContractError as exc:
        raise RuntimeError(f"unexpected follower reply {reply!r}") from exc


class Leader:
    def __init__(self, name, term, peers, log=(), commit_index=0):
        if not valid_name(name) or not valid_term(term):
            raise ValueError("name is a valid name and term is a valid term")
        if type(peers) not in (list, tuple) or not 1 <= len(peers) <= MAX_PEERS - 1:
            raise ValueError("peers are 1 to MAX_PEERS - 1 names")
        if not all(valid_name(peer) for peer in peers) or len(set(peers)) != len(peers) or name in peers:
            raise ValueError("peers are distinct valid names other than the leader")
        entries = _log(log, term)
        if type(commit_index) is not int or not 0 <= commit_index <= len(entries):
            raise ValueError("commit_index is an integer within the log")
        self._name = name
        self._term = term
        self._role = "leader"
        self._log = entries
        self._commit = commit_index
        self._next = dict.fromkeys(sorted(peers), len(entries) + 1)
        self._match = dict.fromkeys(sorted(peers), 0)

    def _peer(self, peer):
        if type(peer) is not str or peer not in self._next:
            raise ValueError("peer is a configured peer")

    def _require_leader(self):
        if self._role != "leader":
            raise ContractError("not_leader")

    def propose(self, command):
        if not valid_command(command):
            raise ValueError("command matches COMMAND")
        self._require_leader()
        if len(self._log) >= MAX_LOG:
            raise ContractError("capacity")
        self._log.append(Entry(self._term, command))
        return len(self._log)

    def request_for(self, peer):
        self._peer(peer)
        self._require_leader()
        prev = self._next[peer] - 1
        prev_term = self._log[prev - 1].term if prev else 0
        entries = self._log[prev:prev + MAX_BATCH]
        return encode_append(self._term, self._name, prev, prev_term, entries, self._commit)

    def on_reply(self, peer, reply):
        self._peer(peer)
        decoded = _decode(reply)
        if decoded.term > self._term:
            self._term = decoded.term
            self._role = "follower"
            return
        if self._role != "leader" or decoded.term < self._term:
            return
        if decoded.status == "stale":
            raise RuntimeError("stale reply at the leader term")
        if decoded.status == "appended":
            self._appended(peer, decoded.match_index)
        else:
            self._backtrack(peer, decoded.conflict_index, decoded.conflict_term)

    def _appended(self, peer, match_index):
        if match_index > len(self._log):
            raise RuntimeError("follower matched beyond the leader log")
        self._match[peer] = max(self._match[peer], match_index)
        self._next[peer] = max(self._next[peer], match_index + 1)
        self._advance()

    def _last_index_of(self, term):
        for index in range(len(self._log), 0, -1):
            if self._log[index - 1].term == term:
                return index
            if self._log[index - 1].term < term:
                return 0
        return 0

    def _backtrack(self, peer, conflict_index, conflict_term):
        candidate = conflict_index
        last = self._last_index_of(conflict_term) if conflict_term else 0
        if last:
            candidate = last + 1
        self._next[peer] = max(self._match[peer] + 1, min(candidate, self._next[peer] - 1))

    def _advance(self):
        majority = (len(self._next) + 1) // 2 + 1
        for index in range(len(self._log), self._commit, -1):
            if self._log[index - 1].term != self._term:
                return
            if 1 + sum(match >= index for match in self._match.values()) >= majority:
                self._commit = index
                return

    def snapshot(self):
        return {"term": self._term, "role": self._role, "log": [list(entry) for entry in self._log],
                "commit_index": self._commit, "next_index": dict(self._next), "match_index": dict(self._match)}
'''

GOLD_WIRE = FUTURE + '''
from .contract import (MAX_LOG, ContractError, decode_append, encode_appended, encode_conflict, encode_stale,
                       error_reply, valid_name)


def _decode_append(request):
    return decode_append(request)


def _appended(term, match_index):
    return encode_appended(term, match_index)


def _conflict(term, conflict_index, conflict_term):
    return encode_conflict(term, conflict_index, conflict_term)


def _stale(term):
    return encode_stale(term)


def _error(code):
    return error_reply(code)
'''

FOLLOWER_HEAD = '''

class Follower:
    def __init__(self, name):
        if not valid_name(name):
            raise ValueError("name is a valid name")
        self._name = name
        self._term = 0
        self._leader = None
        self._log = []
        self._commit = 0
        self._applied = 0
        self._state = {}

    def handle(self, request):
        try:
            return self._handle(_decode_append(request))
        except ContractError as exc:
            return _error(exc.code)
'''

GOLD_LOGIC = FOLLOWER_HEAD + '''
    def _adopt(self, append):
        self._term = append.term
        self._leader = append.leader

    def _first_index(self, index, term):
        for _ in range(MAX_LOG):
            if index == 1 or self._log[index - 2].term != term:
                return index
            index -= 1
        raise RuntimeError("log scan bound exceeded")

    def _merged(self, append):
        log = self._log
        for offset, entry in enumerate(append.entries):
            index = append.prev_log_index + offset + 1
            if index > len(log):
                return log + list(append.entries[offset:])
            if log[index - 1].term != entry.term:
                if index <= self._commit:
                    raise ContractError("committed_conflict")
                return log[:index - 1] + list(append.entries[offset:])
        return list(log)

    def _handle(self, append):
        if append.term < self._term:
            return _stale(self._term)
        prev = append.prev_log_index
        if prev > len(self._log):
            self._adopt(append)
            return _conflict(self._term, len(self._log) + 1, 0)
        if prev and self._log[prev - 1].term != append.prev_log_term:
            if prev <= self._commit:
                raise ContractError("committed_conflict")
            self._adopt(append)
            conflict_term = self._log[prev - 1].term
            return _conflict(self._term, self._first_index(prev, conflict_term), conflict_term)
        log = self._merged(append)
        self._adopt(append)
        self._log = log
        match_index = prev + len(append.entries)
        self._commit = max(self._commit, min(append.leader_commit, match_index))
        return _appended(self._term, match_index)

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
                "commit_index": self._commit, "last_applied": self._applied, "state": dict(sorted(self._state.items()))}
'''

CONTRACT_PATH = "raft/contract.py"
LEADER_PATH = "raft/leader.py"
FOLLOWER_PATH = "raft/follower.py"
LEADER_SOURCES = {CONTRACT_PATH: GOLD_CONTRACT, LEADER_PATH: GOLD_LEADER}
FOLLOWER_SOURCES = {FOLLOWER_PATH: GOLD_WIRE + GOLD_LOGIC}
