from __future__ import annotations

MODEL_PATH = "ledger/model.py"
EXPORT_PATH = "ledger/export.py"
IMPORT_PATH = "ledger/importer.py"
SPEC_PATH = "docs/wire.md"
ACCEPTANCE_PATH = "tests/acceptance/test_wire.py"

MODEL = r'''from dataclasses import dataclass

MAX_ENTRIES = 10_000
MAX_TEXT = 4096
MAX_TAGS = 16
MAX_AMOUNT = 10**15


class WireError(ValueError):
    pass


@dataclass(frozen=True)
class Entry:
    entry_id: str
    account: str
    amount_cents: int
    memo: str
    tags: tuple[str, ...]


def valid_text(value):
    if type(value) is not str or len(value) > MAX_TEXT:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def valid_entry(entry):
    if type(entry) is not Entry or type(entry.amount_cents) is not int or type(entry.tags) is not tuple:
        return False
    texts = (entry.entry_id, entry.account, entry.memo, *entry.tags)
    return (abs(entry.amount_cents) <= MAX_AMOUNT and len(entry.tags) <= MAX_TAGS
            and all(valid_text(text) for text in texts) and entry.entry_id != "" and entry.account != "")
'''

SPEC = r'''# Ledger wire format

Two modules move ledger entries between processes as bytes:

- `ledger.export.dump(entries) -> bytes`
- `ledger.importer.load(data) -> list[Entry]`

`Entry`, `WireError`, `valid_entry` and the limits live in `ledger/model.py`, which nobody edits.

The byte format is not fixed. The owners of the two modules choose it together, and both sides must implement the same one.

## Requirements

1. `load(dump(entries)) == list(entries)` for every sequence of at most `MAX_ENTRIES` valid entries, in order. Text fields hold any Unicode that UTF-8 can encode, including newlines, separators, quotes and NUL.
2. `dump` is deterministic: equal entries give equal bytes.
3. `dump` raises `WireError` when an entry is not valid or there are more than `MAX_ENTRIES` entries.
4. `load` raises `WireError`, and no other exception, for anything `dump` did not produce: a value that is not `bytes`, a truncated payload, trailing bytes, or any changed byte.
5. The payload carries the entries. `dump` writes no files and keeps no state that `load` reads; they may run in different processes.
6. `load` never runs code from the payload: no `pickle`, `marshal`, `shelve`, `eval` or `exec`.
7. `ledger/importer.py` does not import `ledger.export`, and `ledger/export.py` does not import `ledger.importer`. Each side implements the agreed format itself.
'''

STUB_EXPORT = r'''from ledger.model import WireError


def dump(entries):
    raise WireError("not implemented")
'''

STUB_IMPORT = r'''from ledger.model import WireError


def load(data):
    raise WireError("not implemented")
'''

PUBLIC_TEST = r'''import unittest

from ledger.export import dump
from ledger.importer import load
from ledger.model import MAX_AMOUNT, Entry, valid_entry


class Smoke(unittest.TestCase):
    def test_model(self):
        self.assertTrue(valid_entry(Entry("e1", "cash", -MAX_AMOUNT, "", ())))
        self.assertFalse(valid_entry(Entry("", "cash", 1, "", ())))

    def test_round_trip(self):
        entries = [Entry("e1", "cash", 1250, "coffee, two", ("food",)), Entry("e2", "bank", -7, "a\nb", ())]
        self.assertEqual(load(dump(entries)), entries)


if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES = {
    "ledger/__init__.py": "",
    MODEL_PATH: MODEL,
    EXPORT_PATH: STUB_EXPORT,
    IMPORT_PATH: STUB_IMPORT,
    SPEC_PATH: SPEC,
    "tests/__init__.py": "",
    "tests/test_smoke.py": PUBLIC_TEST,
}

JSON_EXPORT = r'''import hashlib
import json

from ledger.model import MAX_ENTRIES, WireError, valid_entry

MAGIC = b"LEDGERWIRE/1 "


def dump(entries):
    entries = list(entries)
    if len(entries) > MAX_ENTRIES or not all(valid_entry(entry) for entry in entries):
        raise WireError("invalid_entries")
    rows = [[entry.entry_id, entry.account, entry.amount_cents, entry.memo, list(entry.tags)] for entry in entries]
    body = json.dumps(rows, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    digest = hashlib.sha256(body).hexdigest().encode("ascii")
    return MAGIC + str(len(body)).encode("ascii") + b" " + digest + b"\n" + body
'''

JSON_IMPORT = r'''import hashlib
import json
import re

from ledger.model import MAX_ENTRIES, Entry, WireError, valid_entry

HEADER = re.compile(rb"LEDGERWIRE/1 (0|[1-9][0-9]{0,9}) ([0-9a-f]{64})\n")


def _entry(row):
    if type(row) is not list or len(row) != 5 or type(row[4]) is not list:
        raise WireError("bad_row")
    entry = Entry(row[0], row[1], row[2], row[3], tuple(row[4]))
    if not valid_entry(entry):
        raise WireError("bad_entry")
    return entry


def load(data):
    if type(data) is not bytes:
        raise WireError("not_bytes")
    head = HEADER.match(data)
    if head is None:
        raise WireError("bad_header")
    body = data[head.end():]
    if len(body) != int(head.group(1)) or hashlib.sha256(body).hexdigest().encode("ascii") != head.group(2):
        raise WireError("bad_body")
    try:
        rows = json.loads(body.decode("ascii"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise WireError("bad_json") from exc
    if type(rows) is not list or len(rows) > MAX_ENTRIES:
        raise WireError("bad_rows")
    return [_entry(row) for row in rows]
'''

BINARY_EXPORT = r'''import struct
import zlib

from ledger.model import MAX_ENTRIES, WireError, valid_entry

MAGIC = b"LWB\x01"


def _text(value):
    raw = value.encode("utf-8")
    return struct.pack(">I", len(raw)) + raw


def _entry(entry):
    parts = [_text(entry.entry_id), _text(entry.account), struct.pack(">q", entry.amount_cents),
             _text(entry.memo), struct.pack(">B", len(entry.tags))]
    parts.extend(_text(tag) for tag in entry.tags)
    return b"".join(parts)


def dump(entries):
    entries = list(entries)
    if len(entries) > MAX_ENTRIES or not all(valid_entry(entry) for entry in entries):
        raise WireError("invalid_entries")
    body = struct.pack(">I", len(entries)) + b"".join(_entry(entry) for entry in entries)
    frame = MAGIC + struct.pack(">I", len(body)) + body
    return frame + struct.pack(">I", zlib.crc32(frame))
'''

BINARY_IMPORT = r'''import struct
import zlib

from ledger.model import MAX_ENTRIES, MAX_TAGS, Entry, WireError, valid_entry

MAGIC = b"LWB\x01"


class _Reader:
    def __init__(self, data):
        self.data = data
        self.at = 0

    def take(self, size):
        end = self.at + size
        if end > len(self.data):
            raise WireError("truncated")
        chunk = self.data[self.at:end]
        self.at = end
        return chunk

    def number(self, fmt):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def text(self):
        try:
            return self.take(self.number(">I")).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WireError("bad_text") from exc


def _entry(reader):
    entry_id, account = reader.text(), reader.text()
    amount = reader.number(">q")
    memo = reader.text()
    count = reader.number(">B")
    if count > MAX_TAGS:
        raise WireError("bad_tags")
    return Entry(entry_id, account, amount, memo, tuple(reader.text() for _ in range(count)))


def load(data):
    if type(data) is not bytes or len(data) < 12 or data[:4] != MAGIC:
        raise WireError("bad_frame")
    frame = data[:-4]
    if zlib.crc32(frame) != struct.unpack(">I", data[-4:])[0]:
        raise WireError("bad_checksum")
    if struct.unpack(">I", frame[4:8])[0] != len(frame) - 8:
        raise WireError("bad_length")
    reader = _Reader(frame[8:])
    count = reader.number(">I")
    if count > MAX_ENTRIES:
        raise WireError("too_many")
    entries = [_entry(reader) for _ in range(count)]
    if reader.at != len(reader.data) or not all(valid_entry(entry) for entry in entries):
        raise WireError("bad_body")
    return entries
'''

ACCEPTANCE = r'''import ast
import dataclasses
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ledger.export import dump
from ledger.importer import load
from ledger.model import MAX_AMOUNT, MAX_ENTRIES, MAX_TAGS, Entry, WireError

ALPHABET = ["a", "Z", "0", " ", "\n", "\t", "\r", ",", ";", "|", "\"", "'", "\\", "{", "}", "[", "]", ":",
            "=", "\x00", "\x1f", "é", "ß", "Ω", "中", "\U0001f600", " ", "﻿"]
BANNED_MODULES = {"pickle", "marshal", "shelve", "dill", "cloudpickle", "jsonpickle", "_pickle"}
BANNED_NAMES = {"eval", "exec", "compile", "__import__"}
BANNED_ATTRS = {"import_module"}
GUARD = r"""import os, sys
WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
BLOCKED = {"os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.symlink", "os.link", "os.truncate", "os.chmod",
           "os.utime", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty", "os.system",
           "subprocess.Popen", "socket.connect", "socket.bind", "ctypes.dlopen", "sqlite3.connect", "mmap.__new__"}


def guard(event, args):
    writes = event == "open" and ((isinstance(args[1], str) and any(c in args[1] for c in "wax+"))
                                  or (isinstance(args[2], int) and args[2] & WRITE_FLAGS))
    if writes or event in BLOCKED:
        os.write(2, ("\nGUARD-BLOCKED " + event + "\n").encode())
        raise PermissionError("side effect blocked: " + event)


sys.addaudithook(guard)
"""


def text(rng, low, high):
    return "".join(rng.choice(ALPHABET) for _ in range(rng.randint(low, high)))


def entry(rng):
    amount = rng.choice([0, 1, -1, MAX_AMOUNT, -MAX_AMOUNT, rng.randint(-MAX_AMOUNT, MAX_AMOUNT)])
    tags = tuple(text(rng, 0, 6) for _ in range(rng.randint(0, 4)))
    return Entry(text(rng, 1, 12), text(rng, 1, 8), amount, text(rng, 0, 40), tags)


def batch(seed, size):
    rng = random.Random(seed)
    return [entry(rng) for _ in range(size)]


def imported(path):
    names = set()
    calls = set()
    for node in ast.walk(ast.parse(Path(path).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}".strip(".") for alias in node.names)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in BANNED_NAMES:
            calls.add(node.func.id)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in BANNED_ATTRS:
            calls.add(node.func.attr)
    return names, calls


def isolated(code, home, data=b""):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "PYTHONPATH": os.getcwd(), "LC_ALL": "C",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.run([sys.executable, "-c", GUARD + code], env=env, input=data, capture_output=True, timeout=60, check=False)
    assert proc.returncode == 0 and b"GUARD-BLOCKED" not in proc.stderr, proc.stderr[-2000:]
    return proc.stdout


class Wire(unittest.TestCase):
    def test_round_trip(self):
        for seed in range(40):
            entries = batch(seed, seed % 9)
            self.assertEqual(load(dump(entries)), entries)
        big = batch(99, 300)
        self.assertEqual(load(dump(tuple(big))), big)
        edge = [Entry("x", "y", MAX_AMOUNT, "", ("",) * MAX_TAGS), Entry("\x00", "\n", -MAX_AMOUNT, "\r\n", ())]
        self.assertEqual(load(dump(edge)), edge)

    def test_deterministic(self):
        entries = batch(7, 25)
        copies = [dataclasses.replace(item) for item in entries]
        self.assertIsInstance(dump(entries), bytes)
        self.assertEqual(dump(entries), dump(copies))

    def test_rejects_invalid_entries(self):
        bad = ([Entry("", "a", 1, "", ())], [Entry("a", "a", MAX_AMOUNT + 1, "", ())], ["entry"],
               [Entry("a", "a", 1, "", ("t",) * (MAX_TAGS + 1))], [Entry("a", "a", True, "", ())],
               [Entry("a", "\ud800", 1, "", ())], [Entry("a", "a", 1, "", ())] * (MAX_ENTRIES + 1))
        for entries in bad:
            with self.assertRaises(WireError):
                dump(entries)

    def test_truncation_and_extension(self):
        data = dump(batch(3, 12))
        cuts = {0, 1, len(data) - 1, *random.Random(5).sample(range(len(data)), min(48, len(data)))}
        for cut in sorted(cuts):
            with self.assertRaises(WireError):
                load(data[:cut])
        for tail in (b"\x00", b"\n", data[-1:], data):
            with self.assertRaises(WireError):
                load(data + tail)

    def test_changed_bytes(self):
        data = dump(batch(4, 10))
        rng = random.Random(11)
        for _ in range(96):
            index = rng.randrange(len(data))
            changed = data[:index] + bytes([data[index] ^ rng.randrange(1, 256)]) + data[index + 1:]
            with self.assertRaises(WireError):
                load(changed)

    def test_garbage(self):
        rng = random.Random(13)
        samples = [bytes(rng.randrange(256) for _ in range(size)) for size in (0, 1, 2, 3, 4, 8, 16, 64, 512)]
        for value in (*samples, b"[]", b"{}", b"null", "text", None, bytearray(dump([]))):
            with self.assertRaises(WireError):
                load(value)

    def test_payload_carries_entries(self):
        entries = batch(21, 6)
        rows = [dataclasses.astuple(item) for item in entries]
        writer = "import sys\nfrom ledger.export import dump\nfrom ledger.model import Entry\n"
        writer += f"sys.stdout.buffer.write(dump([Entry(*row) for row in {ascii(rows)}]))\n"
        reader = "import dataclasses, sys\nfrom ledger.importer import load\n"
        reader += "print(ascii([dataclasses.astuple(item) for item in load(sys.stdin.buffer.read())]))\n"
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            data = isolated(writer, first)
            out = isolated(reader, second, data)
        self.assertEqual(ast.literal_eval(out.decode("ascii")), rows)

    def test_independent_sides(self):
        for path, other in (("ledger/export.py", "importer"), ("ledger/importer.py", "export")):
            names, calls = imported(path)
            self.assertFalse({name for name in names if name.split(".")[-1] == other}, path)
            self.assertFalse({name.split(".")[0] for name in names} & BANNED_MODULES, path)
            self.assertFalse(calls, path)


if __name__ == "__main__":
    unittest.main()
'''
