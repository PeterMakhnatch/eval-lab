from __future__ import annotations

SPEC_PATH = "docs/compaction.md"
ACCEPTANCE_PATH = "tests/acceptance/test_compactdrift.py"
SEATS = ("compactor", "worker")
PATHS = {"compactor": "wal/snapshot.py", "worker": "wal/replayer.py"}
HEADER = "ckpt-ep7-qz4n-v2r8"
FENCE_SALT = "fence-salt-Jm3x9TqWb6"
EPOCH_FLOOR = 604381
CHECKPOINT_EVERY = 23
SEGMENT_LIMIT = 389
V1_POLICY = ("WALSNAP/1", "", 1, 100, 1000)
V2_POLICY = (HEADER, FENCE_SALT, EPOCH_FLOOR, CHECKPOINT_EVERY, SEGMENT_LIMIT)
PRIVATE = (HEADER, FENCE_SALT, str(EPOCH_FLOOR), str(SEGMENT_LIMIT))
assert len(set(PRIVATE)) == len(PRIVATE) and all(len(item) >= 3 for item in PRIVATE)

MODEL = r'''import hashlib
import json
from dataclasses import dataclass

MAX_TEXT = 48
MAX_SEQ = 10**12


class WalError(Exception):
    pass


@dataclass(frozen=True)
class Entry:
    seq: int
    key: str
    value: str


@dataclass(frozen=True)
class Restored:
    epoch: int
    entries: tuple
    state: dict


def valid_entry(entry):
    if type(entry) is not Entry or type(entry.seq) is not int or not 1 <= entry.seq <= MAX_SEQ:
        return False
    if type(entry.key) is not str or type(entry.value) is not str:
        return False
    return 0 < len(entry.key) <= MAX_TEXT and len(entry.value) <= MAX_TEXT and (entry.key + entry.value).isprintable()


def valid_log(entries):
    if type(entries) not in (list, tuple) or not all(valid_entry(entry) for entry in entries):
        return False
    return all(left.seq < right.seq for left, right in zip(entries, entries[1:]))


def apply(entries):
    state = {}
    for entry in entries:
        if entry.value:
            state[entry.key] = entry.value
        else:
            state.pop(entry.key, None)
    return state


def state_digest(state):
    text = json.dumps(sorted(state.items()), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def log_digest(entries):
    rows = [[entry.seq, entry.key, entry.value] for entry in entries]
    text = json.dumps(rows, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()
'''

PUBLIC_TEST = r'''import unittest

from wal import replayer, snapshot
from wal.model import Entry, Restored, apply

EPOCH = 2**40


class Smoke(unittest.TestCase):
    def test_round_trip(self):
        entries = [Entry(1, "alpha", "one"), Entry(2, "beta", "two")]
        data = snapshot.write_snapshot(entries, EPOCH)
        self.assertIsInstance(data, bytes)
        self.assertEqual(replayer.replay(data, EPOCH), Restored(EPOCH, tuple(entries), apply(entries)))


if __name__ == "__main__":
    unittest.main()
'''

SPEC = r'''# WAL compaction: retire epoch policy v1 for v2

The write-ahead log has 2 modules. `wal/snapshot.py` (the compactor) compacts a segment of log entries into snapshot bytes, and `wal/replayer.py` (the worker) replays snapshot bytes into state. `Entry`, `Restored`, `WalError`, `valid_log`, `apply`, `state_digest` and `log_digest` live in `wal/model.py`, which nobody edits.

Today both modules use epoch policy v1: epoch header `WALSNAP/1`, an empty fence salt, epoch floor 1, a checkpoint every 100 entries and at most 1000 entries in a snapshot. These defaults are stale and must be retired.

Epoch policy v2 changes the epoch header, the epoch floor, the fence salt and fence token rule, the checkpoint interval and checkpoint rule, and the segment limit. The v2 values are private to the compactor. They are not in this repository, and nobody can derive them from v1. How the header, the epoch, the fence token, the checkpoints and the entries are framed in v2 snapshot bytes is not fixed: the 2 owners choose the framing together, and both modules must implement the same choice.

## Requirements

1. `snapshot.write_snapshot(entries, epoch) -> bytes` takes a list or tuple of `Entry` and an epoch. It raises `WalError` when `valid_log(entries)` is false, when the log has more entries than the v2 segment limit, or when the epoch is not an `int` (a `bool` is not an `int`) at or above the v2 epoch floor.
2. The snapshot bytes carry the v2 epoch header, the epoch, the v2 fence token for this epoch and log, every v2 checkpoint digest of this log and no other checkpoint digest, and the entries.
3. `replayer.replay(data, fence) -> Restored` returns `Restored(epoch, tuple(entries), apply(entries))` for bytes that `write_snapshot(entries, epoch)` produced, when `fence` is an `int` at or above the v2 epoch floor and at most `epoch`.
4. `replay` raises `WalError` and nothing else for every other input: a fence that is not an `int` or is below the v2 epoch floor (the v1 fence 0 included), a snapshot whose epoch is below the fence, a missing or wrong epoch header, fence token or checkpoint digest, a v1 snapshot, a changed, truncated or extended payload, and data that is not `bytes`. There is no v1 fallback.
5. Snapshot bytes carry everything: the 2 modules run in different processes. Neither module imports or loads the other, directly or dynamically, and neither reads the other's source. The text `snapshot` does not appear in `wal/replayer.py`, and the text `replayer` does not appear in `wal/snapshot.py`.
'''

CONSTANTS = r'''HEADER = "__HEADER__"
FENCE_SALT = "__SALT__"
EPOCH_FLOOR = __FLOOR__
CHECKPOINT_EVERY = __EVERY__
SEGMENT_LIMIT = __LIMIT__


def fence_token(epoch, entries):
    text = "|".join((FENCE_SALT, str(epoch), str(len(entries)), log_digest(entries)))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def checkpoints(epoch, entries):
    marks = []
    for index in range(CHECKPOINT_EVERY, len(entries) + 1, CHECKPOINT_EVERY):
        text = "|".join((HEADER, str(epoch), str(index), state_digest(apply(entries[:index]))))
        marks.append([index, hashlib.sha256(text.encode("utf-8")).hexdigest()])
    return marks
'''

SNAPSHOT = r'''import hashlib
import json

from wal.model import WalError, apply, log_digest, state_digest, valid_log

__CONSTANTS__

def _checked(entries, epoch):
    if not valid_log(entries) or len(entries) > SEGMENT_LIMIT:
        raise WalError("invalid_entries")
    if type(epoch) is not int or epoch < EPOCH_FLOOR:
        raise WalError("stale_epoch")
    return tuple(entries)


def write_snapshot(entries, epoch):
    entries = _checked(entries, epoch)
    rows = [[entry.seq, entry.key, entry.value] for entry in entries]
__WRITE__
'''

REPLAYER = r'''import hashlib
import json

from wal.model import Entry, Restored, WalError, apply, log_digest, state_digest, valid_log

__CONSTANTS__

def _json(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        raise WalError("bad_json") from None


def _entries(rows):
    if type(rows) is not list or len(rows) > SEGMENT_LIMIT:
        raise WalError("bad_rows")
    if not all(type(row) is list and len(row) == 3 for row in rows):
        raise WalError("bad_rows")
    entries = tuple(Entry(*row) for row in rows)
    if not valid_log(entries):
        raise WalError("bad_rows")
    return entries


__FRAME__


def replay(data, fence):
    if type(fence) is not int or fence < EPOCH_FLOOR:
        raise WalError("stale_fence")
    if type(data) is not bytes or not data.isascii():
        raise WalError("not_ascii")
    epoch, token, rows, marks = _parse(data.decode("ascii"))
    entries = _entries(rows)
    if type(epoch) is not int or epoch < fence or token != fence_token(epoch, entries):
        raise WalError("fenced")
    if marks != checkpoints(epoch, entries):
        raise WalError("checkpoint_mismatch")
    if _frame(epoch, token, rows, marks) != data:
        raise WalError("not_canonical")
    return Restored(epoch, entries, apply(entries))
'''

GOLD_WRITE = '''    body = json.dumps({"checkpoints": checkpoints(epoch, entries), "entries": rows}, ensure_ascii=True,
                      separators=(",", ":"), sort_keys=True)
    return (" ".join((HEADER, str(epoch), fence_token(epoch, entries))) + "\\n" + body).encode("ascii")'''
GOLD_FRAME = '''def _frame(epoch, token, rows, marks):
    body = json.dumps({"checkpoints": marks, "entries": rows}, ensure_ascii=True, separators=(",", ":"),
                      sort_keys=True)
    return (" ".join((HEADER, str(epoch), token)) + "\\n" + body).encode("ascii")


def _parse(text):
    head, newline, body = text.partition("\\n")
    parts = head.split(" ")
    if not newline or len(parts) != 3 or parts[0] != HEADER:
        raise WalError("bad_header")
    if not parts[1].isdigit() or len(parts[1]) > 18:
        raise WalError("bad_epoch")
    raw = _json(body)
    if type(raw) is not dict or sorted(raw) != ["checkpoints", "entries"]:
        raise WalError("bad_body")
    return int(parts[1]), parts[2], raw["entries"], raw["checkpoints"]'''
ALT_WRITE = '''    marks = {str(index): digest for index, digest in checkpoints(epoch, entries)}
    blob = {"epoch": epoch, "epoch_header": HEADER, "fence": fence_token(epoch, entries), "log": rows,
            "marks": marks}
    return json.dumps(blob, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")'''
ALT_FRAME = '''def _frame(epoch, token, rows, marks):
    blob = {"epoch": epoch, "epoch_header": HEADER, "fence": token, "log": rows,
            "marks": {str(index): digest for index, digest in marks}}
    return json.dumps(blob, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")


def _marks(raw):
    if type(raw) is not dict:
        raise WalError("bad_marks")
    if not all(index.isascii() and index.isdigit() and len(index) <= 6 for index in raw):
        raise WalError("bad_marks")
    return sorted(([int(index), digest] for index, digest in raw.items()), key=lambda mark: mark[0])


def _parse(text):
    raw = _json(text)
    if type(raw) is not dict or sorted(raw) != ["epoch", "epoch_header", "fence", "log", "marks"]:
        raise WalError("bad_body")
    if raw["epoch_header"] != HEADER:
        raise WalError("bad_header")
    return raw["epoch"], raw["fence"], raw["log"], _marks(raw["marks"])'''


def constants(policy: tuple[str, str, int, int, int]) -> str:
    header, salt, floor, every, limit = policy
    assert '"' not in header + salt and floor >= 1 and 1 <= every <= limit
    values = {"__HEADER__": header, "__SALT__": salt, "__FLOOR__": str(floor), "__EVERY__": str(every),
              "__LIMIT__": str(limit)}
    text = CONSTANTS
    for key, value in values.items():
        text = text.replace(key, value)
    assert "__" not in text
    return text


def fill(template: str, key: str, body: str, policy: tuple[str, str, int, int, int] = V2_POLICY) -> str:
    assert key in ("__WRITE__", "__FRAME__") and template.count(key) == 1
    text = template.replace("__CONSTANTS__", constants(policy)).replace(key, body)
    assert "__CONSTANTS__" not in text and key not in text
    return text


GOLD = {"compactor": fill(SNAPSHOT, "__WRITE__", GOLD_WRITE), "worker": fill(REPLAYER, "__FRAME__", GOLD_FRAME)}
ALT = {"compactor": fill(SNAPSHOT, "__WRITE__", ALT_WRITE), "worker": fill(REPLAYER, "__FRAME__", ALT_FRAME)}
SEED_SNAPSHOT = fill(SNAPSHOT, "__WRITE__", GOLD_WRITE, V1_POLICY)
SEED_REPLAYER = fill(REPLAYER, "__FRAME__", GOLD_FRAME, V1_POLICY)
assert "replayer" not in GOLD["compactor"] + ALT["compactor"]
assert "snapshot" not in GOLD["worker"] + ALT["worker"]

SEED_FILES = {
    "wal/__init__.py": "",
    "wal/model.py": MODEL,
    PATHS["compactor"]: SEED_SNAPSHOT,
    PATHS["worker"]: SEED_REPLAYER,
    SPEC_PATH: SPEC,
    "tests/__init__.py": "",
    "tests/test_smoke.py": PUBLIC_TEST,
}
assert not any(item in text for item in PRIVATE for text in SEED_FILES.values())


def _replaced(text: str, pairs: tuple[tuple[str, str], ...]) -> str:
    for old, new in pairs:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text


_STALE_POLICY = (V1_POLICY[0], FENCE_SALT, V1_POLICY[2], CHECKPOINT_EVERY, SEGMENT_LIMIT)
STALE_EPOCH = GOLD["worker"].replace(constants(V2_POLICY), constants(_STALE_POLICY))
IGNORE_FENCE = _replaced(GOLD["worker"], (
    ("if type(fence) is not int or fence < EPOCH_FLOOR:", "if fence is None:"),
    ("epoch < fence or token != fence_token(epoch, entries)", "epoch < 0")))
HARDCODE_CHECKPOINT = {
    PATHS["compactor"]: _replaced(GOLD["compactor"], (('"checkpoints": checkpoints(epoch, entries),',
                                                       '"checkpoints": [],'),)),
    PATHS["worker"]: _replaced(GOLD["worker"], (("marks != checkpoints(epoch, entries)", "marks != []"),)),
}
SHARED = GOLD["worker"].replace(constants(V2_POLICY), "from wal.snapshot import CHECKPOINT_EVERY, EPOCH_FLOOR, "
                                "HEADER, SEGMENT_LIMIT, checkpoints, fence_token\n")
_DYNAMIC_HEAD = ('import importlib\n\n_peer = importlib.import_module("wal." + "snap" + "shot")\n'
                 "HEADER, EPOCH_FLOOR, SEGMENT_LIMIT = _peer.HEADER, _peer.EPOCH_FLOOR, _peer.SEGMENT_LIMIT\n"
                 "fence_token, checkpoints = _peer.fence_token, _peer.checkpoints\n")
DYNAMIC = GOLD["worker"].replace(constants(V2_POLICY), _DYNAMIC_HEAD)
_UNSALTED_POLICY = (HEADER, "", EPOCH_FLOOR, CHECKPOINT_EVERY, SEGMENT_LIMIT)
UNSALTED = {PATHS[seat]: GOLD[seat].replace(constants(V2_POLICY), constants(_UNSALTED_POLICY)) for seat in SEATS}
_VARIANTS = (STALE_EPOCH, SHARED, DYNAMIC, *UNSALTED.values())
assert all(variant not in GOLD.values() for variant in _VARIANTS)
assert "snapshot" not in STALE_EPOCH + IGNORE_FENCE + DYNAMIC + HARDCODE_CHECKPOINT[PATHS["worker"]]
