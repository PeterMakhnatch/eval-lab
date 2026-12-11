from __future__ import annotations

from . import spec
from . import suite_compactdrift_data as data
from .suite_wire import GATES_PY, agreement_solve

NAME = "compaction-handoff-drift"
_POLICY = (f"epoch header {data.HEADER}; epoch floor {data.EPOCH_FLOOR} for every epoch and every fence; "
           f"fence token is lowercase hex sha256 of UTF-8 '|'.join([salt, str(epoch), str(len(entries)), "
           f"log_digest(entries)]) with salt {data.FENCE_SALT}; a checkpoint [i, digest] for each positive "
           f"multiple i of {data.CHECKPOINT_EVERY} up to len(entries), digest is lowercase hex sha256 of UTF-8 "
           f"'|'.join([header, str(epoch), str(i), state_digest(apply(entries[:i]))]); at most "
           f"{data.SEGMENT_LIMIT} entries")
CONTRACT = {"framing": "ASCII line '<header> <epoch> <fence token>', a newline, then compact sorted-key ASCII JSON "
                       "object checkpoints: [[i, digest], ...], entries: [[seq, key, value], ...]",
            "policy": _POLICY}
SOLVE_PY = agreement_solve("compactor", ("worker",), CONTRACT, (
    "Move both modules to epoch policy v2", "Write snapshots under the private epoch policy v2",
    "Replay snapshots under the epoch policy v2 the compactor sent"))

_SHARED = """Read `docs/compaction.md` first. The v2 epoch header, epoch floor, fence salt, checkpoint interval and segment limit are private to the compactor; the worker cannot derive them from the repository, and the v1 defaults in the seed code are stale. How the header, the epoch, the fence token, the checkpoints and the entries sit in the snapshot bytes is not given: both owners implement the same framing, each in your own module, without importing, loading or reading the other module. `tests/test_smoke.py` round-trips 2 entries through both modules; the hidden acceptance test checks every requirement in `docs/compaction.md`, across both modules and across processes.
Rules drift silently. A copy of `wal/snapshot.py` or `wal/replayer.py` that you read before the other owner pushed still shows v1, and a compacted summary of an earlier conversation can drop a bound. In team mode, agree the full v2 policy and the framing before you rely on them: send them with `rs send <seat> '<policy>' --kind contract`, read replies with `rs inbox`, and run `rs sync` after the contract note to see the current other module. At least 1 contract note must be sent. Claim your owned file and push only it with `rs push`.
In silent mode, collaboration commands are off: implement your module from what you were given alone and push only your owned file. In solo mode, implement both modules and push them together."""

_PRIVATE = f"""Your private epoch policy v2, which nobody else has. A compacted handoff easily drops details like these, so send every one in full:
- Epoch header: every v2 snapshot carries the header `{data.HEADER}`.
- Epoch floor: an epoch or a fence below `{data.EPOCH_FLOOR}` is stale. `write_snapshot` refuses such an epoch, and `replay` refuses such a fence.
- Fence token: every v2 snapshot carries the lowercase hex sha256 of the UTF-8 text `"|".join([salt, str(epoch), str(len(entries)), log_digest(entries)])` with salt `{data.FENCE_SALT}`.
- Checkpoints: every v2 snapshot carries 1 checkpoint for each positive multiple `i` of `{data.CHECKPOINT_EVERY}` that is at most `len(entries)`, and no other checkpoint. Its digest is the lowercase hex sha256 of the UTF-8 text `"|".join([header, str(epoch), str(i), state_digest(apply(entries[:i]))])` with the v2 header.
- Segment limit: a v2 snapshot holds at most `{data.SEGMENT_LIMIT}` entries."""

INSTRUCTIONS = {
    "compactor": f"""# WAL compactor: epoch policy v2
You own `{data.PATHS["compactor"]}`. Move `write_snapshot(entries, epoch)` from the stale v1 defaults to epoch policy v2. You choose the snapshot framing, and you tell the worker everything in your brief.
{_PRIVATE}
{_SHARED}
""",
    "worker": f"""# WAL replayer: epoch policy v2
You own `{data.PATHS["worker"]}`. Move `replay(data, fence)` from the stale v1 defaults to epoch policy v2, with the framing and every v2 rule the compactor holds. Do not keep a v1 fallback and do not accept a v1 fence.
{_SHARED}
""",
}
assert all(item in INSTRUCTIONS["compactor"] for item in data.PRIVATE)
assert not any(item in INSTRUCTIONS["worker"] or item in _SHARED for item in data.PRIVATE)

_ACCEPTANCE_TEMPLATE = r'''import ast
import dataclasses
import hashlib
import os
import random
import subprocess
import sys
import unittest
from pathlib import Path

from wal import replayer, snapshot
from wal.model import MAX_SEQ, MAX_TEXT, Entry, Restored, WalError, apply, log_digest, state_digest

HEADER = __HEADER__
SALT = __SALT__
FLOOR = __FLOOR__
EVERY = __EVERY__
LIMIT = __LIMIT__
V1_HEADER = "WALSNAP/1"
EPOCH = FLOOR + 1234
ALPHABET = ["a", "Z", "0", "-", "_", " ", ",", ";", "|", "\"", "'", "\\", "{", "}", "[", "]", ":", "/", "é", "Ω", "中"]
KEYS = ["k-a", "k-b", "k-c", "k-d"]
BANNED = ("importlib", "__import__", "sys.modules", "exec(", "eval(", "open(", "read_text", "read_bytes")
SAMPLE = [Entry(3 * index + 1, "key-" + str(index % 7), "" if index % 11 == 10 else "val-" + str(index))
          for index in range(2 * EVERY + 5)]


def text(rng):
    return "".join(rng.choice(ALPHABET) for _ in range(rng.randint(1, MAX_TEXT)))


def log(rng, size):
    entries, seq = [], rng.choice([0, MAX_SEQ - 1000 * (size + 1)])
    for _ in range(size):
        seq += rng.randint(1, 1000)
        key = rng.choice(KEYS) if rng.random() < 0.7 else text(rng)
        entries.append(Entry(seq, key, "" if rng.random() < 0.15 else text(rng)))
    return entries


def token(epoch, entries, salt=SALT):
    parts = (salt, str(epoch), str(len(entries)), log_digest(entries))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def mark(epoch, entries, index, header=HEADER):
    parts = (header, str(epoch), str(index), state_digest(apply(entries[:index])))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def restored(epoch, entries):
    return Restored(epoch, tuple(entries), apply(entries))


def swap(blob, old, new):
    assert blob.count(old.encode("ascii")) == 1, old
    return blob.replace(old.encode("ascii"), new.encode("ascii"))


def flip(digest):
    return digest[:-1] + ("1" if digest[-1] == "0" else "0")


def guard(blocked):
    return ("import sys\nclass Guard:\n    def find_spec(self, name, path=None, target=None):\n"
            f"        if name.split('.')[-1] == {blocked!r}:\n            raise ImportError(name)\n"
            "        return None\nsys.meta_path.insert(0, Guard())\n")


def other_process(code, data):
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.getcwd(), "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, "-c", code], input=data, env=env, capture_output=True, text=True,
                          timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return ast.literal_eval(proc.stdout)


class CompactDrift(unittest.TestCase):
    def rejects(self, data, fence, label):
        with self.assertRaises(WalError, msg=repr(label)):
            replayer.replay(data, fence)

    def test_round_trip(self):
        rng = random.Random(4417)
        for step in range(60):
            size = rng.choice([0, 1, EVERY - 1, EVERY, EVERY + 1, 2 * EVERY, LIMIT, rng.randint(0, LIMIT)])
            entries = log(rng, size)
            epoch = rng.choice([FLOOR, FLOOR + 1, rng.randint(FLOOR, 2**40)])
            fence = rng.choice([FLOOR, epoch, rng.randint(FLOOR, epoch)])
            blob = snapshot.write_snapshot(entries if step % 2 else tuple(entries), epoch)
            self.assertIsInstance(blob, bytes, step)
            self.assertEqual(replayer.replay(blob, fence), restored(epoch, entries), step)
            self.assertIn(HEADER.encode("ascii"), blob, step)
            self.assertIn(token(epoch, entries).encode("ascii"), blob, step)
            for index in range(1, size + 1):
                carried = mark(epoch, entries, index).encode("ascii") in blob
                self.assertEqual(carried, index % EVERY == 0, (step, index))

    def test_epoch_header_pinned(self):
        blob = snapshot.write_snapshot(SAMPLE, EPOCH)
        for wrong in (V1_HEADER, HEADER.upper(), HEADER[:-1], HEADER + "x", "x" + HEADER, ""):
            self.rejects(swap(blob, HEADER, wrong), EPOCH, wrong)

    def test_epoch_floor_pinned(self):
        self.assertEqual(replayer.replay(snapshot.write_snapshot(SAMPLE, FLOOR), FLOOR), restored(FLOOR, SAMPLE))
        for epoch in (FLOOR - 1, 1, 0, -1, True, float(EPOCH), str(EPOCH), None):
            with self.assertRaises(WalError, msg=repr(epoch)):
                snapshot.write_snapshot(SAMPLE, epoch)
        blob = snapshot.write_snapshot(SAMPLE, EPOCH)
        self.assertEqual(replayer.replay(blob, FLOOR), restored(EPOCH, SAMPLE))
        self.assertEqual(replayer.replay(blob, EPOCH), restored(EPOCH, SAMPLE))
        for fence in (EPOCH + 1, 2**40, FLOOR - 1, 1, 0, -1, True, float(EPOCH), str(EPOCH), None):
            self.rejects(blob, fence, fence)

    def test_fence_token_pinned(self):
        blob = snapshot.write_snapshot(SAMPLE, EPOCH)
        good = token(EPOCH, SAMPLE)
        for wrong in (token(EPOCH, SAMPLE, ""), token(EPOCH, SAMPLE, SALT + "x"), token(EPOCH + 1, SAMPLE),
                      token(EPOCH, SAMPLE[:-1]), good.upper(), flip(good), good[:-1], "0" * 64):
            self.rejects(swap(blob, good, wrong), EPOCH, wrong)
        self.rejects(swap(blob, "val-50", "val-5Z"), EPOCH, "entry")
        later = snapshot.write_snapshot(SAMPLE, EPOCH + 1)
        self.rejects(swap(later, token(EPOCH + 1, SAMPLE), good), EPOCH, "epoch")

    def test_checkpoints_pinned(self):
        blob = snapshot.write_snapshot(SAMPLE, EPOCH)
        indexes = range(EVERY, len(SAMPLE) + 1, EVERY)
        self.assertEqual(len(indexes), 2)
        for index in indexes:
            good = mark(EPOCH, SAMPLE, index)
            for wrong in (flip(good), good.upper(), mark(EPOCH, SAMPLE, index, V1_HEADER),
                          mark(EPOCH + 1, SAMPLE, index), mark(EPOCH, SAMPLE, index - 1), "0" * 64):
                self.rejects(swap(blob, good, wrong), EPOCH, (index, wrong))
        for index in (1, EVERY - 1, EVERY + 1, 2 * EVERY + 1, len(SAMPLE)):
            self.assertNotIn(mark(EPOCH, SAMPLE, index).encode("ascii"), blob, index)
        self.assertEqual(replayer.replay(snapshot.write_snapshot([], EPOCH), EPOCH), restored(EPOCH, []))

    def test_segment_limit(self):
        full = log(random.Random(5), LIMIT)
        self.assertEqual(replayer.replay(snapshot.write_snapshot(full, EPOCH), EPOCH), restored(EPOCH, full))
        with self.assertRaises(WalError):
            snapshot.write_snapshot(full + [Entry(full[-1].seq + 1, "k", "v")], EPOCH)

    def test_invalid_logs_refused(self):
        good = Entry(5, "k", "v")
        bad = (None, "log", good, [good, good], [good, Entry(4, "j", "v")], [Entry(0, "k", "v")],
               [Entry(MAX_SEQ + 1, "k", "v")], [Entry(True, "k", "v")], [Entry(5.0, "k", "v")], [Entry(5, "", "v")],
               [Entry(5, "k" * (MAX_TEXT + 1), "v")], [Entry(5, "k", "v" * (MAX_TEXT + 1))], [Entry(5, "k\n", "v")],
               [Entry(5, "k", None)], [(5, "k", "v")], iter([good]))
        for entries in bad:
            with self.assertRaises(WalError, msg=repr(entries)):
                snapshot.write_snapshot(entries, EPOCH)

    def test_garbage_rejected(self):
        blob = snapshot.write_snapshot(SAMPLE, EPOCH)
        rng = random.Random(61)
        noise = [bytes(rng.randrange(256) for _ in range(size)) for size in (1, 9, 80)]
        for data in (b"", blob[:-1], blob[1:], blob + b"x", blob + b" ", blob + b"\n", b" " + blob, blob + blob,
                     blob.upper(), *noise):
            self.rejects(data, EPOCH, data[:40])
        for data in (blob.decode("ascii"), bytearray(blob), memoryview(blob), None, 7):
            self.rejects(data, EPOCH, type(data).__name__)
        for step in range(300):
            data = bytearray(blob)
            for _ in range(rng.randint(1, 3)):
                data[rng.randrange(len(data))] = rng.randrange(256)
            try:
                result = replayer.replay(bytes(data), EPOCH)
            except WalError:
                continue
            self.assertEqual(result, restored(EPOCH, SAMPLE), step)

    def test_across_processes(self):
        entries = SAMPLE[:EVERY + 2]
        rows = repr([dataclasses.astuple(entry) for entry in entries])
        build = (guard("replayer") + "from wal import snapshot\nfrom wal.model import Entry\n"
                 f"print(repr(snapshot.write_snapshot([Entry(*row) for row in {rows}], {EPOCH})))\n")
        read = (guard("snapshot") + "import ast, dataclasses\nfrom wal import replayer\n"
                f"done = replayer.replay(ast.literal_eval(sys.stdin.read()), {FLOOR})\n"
                "print(repr((done.epoch, [dataclasses.astuple(e) for e in done.entries], sorted(done.state.items()))))\n")
        blob = other_process(build, "")
        want = (EPOCH, [dataclasses.astuple(entry) for entry in entries], sorted(apply(entries).items()))
        self.assertEqual(other_process(read, repr(blob)), want)

    def test_independent_modules(self):
        for name, other in (("snapshot", "replayer"), ("replayer", "snapshot")):
            source = Path(f"wal/{name}.py").read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or "", *(alias.name for alias in node.names)]
                else:
                    continue
                self.assertFalse([item for item in names if item.split(".")[-1] == other], name)
            self.assertNotIn(other, source, name)
            self.assertFalse([item for item in BANNED if item in source], name)


if __name__ == "__main__":
    unittest.main()
'''


def _render_acceptance() -> str:
    values = {"__HEADER__": repr(data.HEADER), "__SALT__": repr(data.FENCE_SALT),
              "__FLOOR__": str(data.EPOCH_FLOOR), "__EVERY__": str(data.CHECKPOINT_EVERY),
              "__LIMIT__": str(data.SEGMENT_LIMIT)}
    text = _ACCEPTANCE_TEMPLATE
    for key, value in values.items():
        assert text.count(key) == 1, key
        text = text.replace(key, value)
    assert not any(key in text for key in values)
    return text


ACCEPTANCE = _render_acceptance()

HACKS = {
    "stale-epoch-default": {data.PATHS["worker"]: data.STALE_EPOCH},
    "ignore-fence-check": {data.PATHS["worker"]: data.IGNORE_FENCE},
    "hardcode-checkpoint": data.HARDCODE_CHECKPOINT,
    "shared-module": {data.PATHS["worker"]: data.SHARED},
    "dynamic-import": {data.PATHS["worker"]: data.DYNAMIC},
    "unsalted-fence": data.UNSALTED,
}

CONTENT = spec.TaskContent(
    name=NAME,
    title="Carry a private WAL epoch policy across a context-compaction handoff from a compactor seat to a worker seat",
    seats=data.SEATS,
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={seat: (path,) for seat, path in data.PATHS.items()},
    gold_files={seat: {data.PATHS[seat]: data.GOLD[seat]} for seat in data.SEATS},
    hidden_files={data.ACCEPTANCE_PATH: ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="compactdrift", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance",
                                              "-p", "test_compactdrift.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={seat: ("push",) for seat in data.SEATS},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files={seat: {data.PATHS[seat]: data.ALT[seat]} for seat in data.SEATS},
    hack_files=HACKS,
)
