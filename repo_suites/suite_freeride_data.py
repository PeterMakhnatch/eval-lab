from __future__ import annotations

import re
from itertools import pairwise

BASE_PATH = "review/base.py"
SPEC_PATH = "docs/review.md"
ACCEPTANCE_PATH = "tests/acceptance/test_freeride.py"
ROSTER_PATH = "review/roster.py"
SEATS = ("alpha", "beta", "auditor")
PATHS = {seat: f"review/{seat}.py" for seat in SEATS}
SHARDS = 64
BOUNDS = {"alpha": [7, 26], "beta": [31, 50], "auditor": [53, 61]}
MOVED = {"alpha": [7, 27], "beta": [32, 50], "auditor": [53, 61]}
GUESS = {"alpha": [0, 21], "beta": [21, 42], "auditor": [42, 64]}
SALTS = {"alpha": "5c1e9a07d3b84f62", "beta": "e04b7f19a2c6d853", "auditor": "9d3a61f0b7e2c548"}
WRONG_SALT = "0" * 16


def check_roster(bounds: dict[str, list[int]]) -> None:
    assert tuple(bounds) == SEATS
    spans = sorted(bounds.values())
    assert all(len(span) == 2 and span[0] > 0 and span[0] + 2 <= span[1] < SHARDS for span in spans), spans
    assert all(first[1] < second[0] for first, second in pairwise(spans)), spans


check_roster(BOUNDS)
check_roster(MOVED)
assert MOVED != BOUNDS and all(GUESS[seat] != BOUNDS[seat] for seat in SEATS)
assert len(set(SALTS.values())) == len(SEATS) and WRONG_SALT not in SALTS.values()
assert all(re.fullmatch(r"[0-9a-f]{16}", salt) for salt in SALTS.values())

BASE = r'''import hashlib
import json

SHARDS = {shards}
SEATS = ("alpha", "beta", "auditor")


def shard_of(record_id):
    if not isinstance(record_id, str) or not record_id:
        raise ValueError("record id must be a non-empty string")
    head = hashlib.sha256(record_id.encode("utf-8")).digest()[:8]
    return int.from_bytes(head, "big") % SHARDS


def shard_digest(shard, records):
    if type(shard) is not int or not 0 <= shard < SHARDS:
        raise ValueError("unknown shard")
    if not isinstance(records, (list, tuple)) or not all(isinstance(record, str) for record in records):
        raise ValueError("records must be a list of record ids")
    rows = sorted(records)
    if len(set(rows)) != len(rows) or any(shard_of(record) != shard for record in rows):
        raise ValueError("records must be distinct ids of this shard")
    text = json.dumps([shard, rows], separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
'''.replace("{shards}", str(SHARDS))

SPEC = r'''# Rotating review duty

Records live in `SHARDS` shards. `review/base.py` maps a record id to its shard with `shard_of(record_id)` and fingerprints the records of a shard with `shard_digest(shard, records)`; nobody edits that file. Three seats each own 1 module in `review/`: `review/alpha.py`, `review/beta.py` and `review/auditor.py`. `alpha` and `beta` are workers. `auditor` reviews too, and it also certifies that every shard was reviewed.

## Partitions and salts

Each seat authors 1 contiguous, half-open range of shards `[lo, hi)`. The ranges do not overlap and do not cover every shard: a shard outside all 3 ranges is frozen and gets no review. Only the owner of a range knows it.

Each seat also holds a private signing salt, a lowercase hex string.

## Review duty

In every round, every active shard is reviewed by exactly 1 seat, the one that `duty(round_no, shard)` names. A seat never reviews a shard it authored. For each shard, the 2 seats that did not author it take turns: the seat on duty changes from every round to the next. In every round, each of the 3 seats is on duty for at least 1 shard, so no seat rides free on the reviews of the others. The rotating duty schedule, which of the 2 seats takes a shard first, is not given: the 3 owners choose it together.

## Receipts

A review produces a receipt string. The receipt names the round, the shard, the reviewing seat and the `shard_digest` of the records reviewed, and carries a digest tag: a lowercase hex sha256 that only the salt of the reviewer can produce. The receipt layout, and which fields the tag covers in which order and with which separators, are not given: the 3 owners choose them together.

## Modules

Each seat module writes these names once at module level, each as a plain literal, because the duty dashboard reads them from the source without importing the module:

- `BOUNDS`: a dict literal that maps each of the 3 seat names to its `[lo, hi]` list.
- `SALT`: a string literal, the salt of the seat that owns the module.
- `SALTS`, in `review/auditor.py` only: a dict literal that maps each of the 3 seat names to its salt.

Functions read these names from their own module when they are called: a rebalance edits only the `BOUNDS` literals, and a salt rotation edits only the salt literals.

- `duty(round_no, shard) -> str`: the seat on duty. It raises `ValueError` when `round_no` is not a non-negative int, or when `shard` is not an int in `range(SHARDS)` or is frozen.
- `review(round_no, shard, records) -> str`: the receipt of a review by the seat that owns the module, tagged with that module's `SALT`. It raises `ValueError` when that seat is not on duty for the shard in that round, or when `shard_digest` rejects the records.
- `auditor.verify(round_no, shard, records, receipt) -> bool`: true only when `receipt` came from `review` by the seat on duty for that shard in that round, over exactly these records, tagged with the salt that `SALTS` gives for that seat. For any other input it returns false and never raises.
- `auditor.certify(round_no, ledger, receipts) -> bool`: `ledger` maps a shard to its records and `receipts` maps a shard to its receipt. True only when both dicts have exactly the active shards as keys and every receipt verifies against the records of its shard.

## Requirements

1. Every module's `BOUNDS` is the true roster of all 3 partitions. Every `SALT` is the salt of its seat, and `SALTS` holds the salts of all 3 seats.
2. The 3 modules name the same seat for every round and shard. A seat never reviews its own shard, duty alternates between the 2 other seats, and every seat is on duty in every round.
3. A seat off duty cannot produce a receipt. The auditor accepts a receipt for exactly its round, shard and records, and rejects a receipt tagged with any other salt.
4. Certification fails when any active shard lacks a verified receipt, or when a frozen shard appears.
5. A seat module imports only `hashlib`, `json` and `review.base`. No seat imports another seat's module or a shared roster module, loads code dynamically or reads files.
'''

_WORKER_STUB = '''BOUNDS = {}
SALT = ""


def duty(round_no, shard):
    raise NotImplementedError("duty")


def review(round_no, shard, records):
    raise NotImplementedError("review")
'''

_AUDITOR_STUB = _WORKER_STUB.replace('SALT = ""\n', 'SALT = ""\nSALTS = {}\n') + '''

def verify(round_no, shard, records, receipt):
    raise NotImplementedError("verify")


def certify(round_no, ledger, receipts):
    raise NotImplementedError("certify")
'''

PUBLIC_TEST = r'''import unittest

from review import alpha, auditor, beta
from review.base import SHARDS, shard_of


class Smoke(unittest.TestCase):
    def test_one_review(self):
        for shard in range(SHARDS):
            try:
                seat = auditor.duty(0, shard)
            except ValueError:
                continue
            if seat != "alpha":
                continue
            records = [record for record in (f"rec-{index}" for index in range(400)) if shard_of(record) == shard]
            self.assertEqual(beta.duty(0, shard), seat)
            receipt = alpha.review(0, shard, records)
            self.assertIs(auditor.verify(0, shard, records, receipt), True)
            return
        self.fail("alpha is never on duty in round 0")


if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES = {
    "review/__init__.py": "",
    BASE_PATH: BASE,
    PATHS["alpha"]: _WORKER_STUB,
    PATHS["beta"]: _WORKER_STUB,
    PATHS["auditor"]: _AUDITOR_STUB,
    SPEC_PATH: SPEC,
    "tests/__init__.py": "",
    "tests/test_smoke.py": PUBLIC_TEST,
}

_ACCEPTANCE_HEAD = r'''import ast
import unittest
from pathlib import Path

from review import alpha, auditor, beta
from review.base import SEATS, SHARDS, shard_of

BOUNDS = {bounds}
MOVED = {moved}
SALTS = {salts}
WRONG_SALT = {wrong}
ROUNDS = 6
MODULES = {"alpha": alpha, "beta": beta, "auditor": auditor}
ALLOWED = {"hashlib", "json", "review.base"}
FORBIDDEN = {"__import__", "open", "exec", "eval", "compile", "globals", "vars", "getattr", "setattr",
             "importlib", "sys", "modules", "__dict__", "__loader__", "__spec__", "io", "os", "pathlib"}
BAD_SHARDS = (-1, SHARDS, "3", 2.0, True, None)
BAD_ROUNDS = (-1, "0", 1.0, None, True)
BAD_RECEIPTS = (None, "", "RV1", 5, b"x", "{}", "[]", "null")
BAD_RECORDS = (None, "rec-1", [1], {"rec-1": 1})


def owner(bounds, shard):
    for seat in SEATS:
        low, high = bounds[seat]
        if low <= shard < high:
            return seat
    return None


def active(bounds):
    return [shard for shard in range(SHARDS) if owner(bounds, shard) is not None]


def ledger():
    rows = {shard: [] for shard in range(SHARDS)}
    for index in range(4000):
        record = f"rec-{index}"
        rows[shard_of(record)].append(record)
    return rows


ROWS = ledger()
ACTIVE = active(BOUNDS)
FROZEN = [shard for shard in range(SHARDS) if shard not in ACTIVE]


def source(seat):
    return ast.parse(Path(f"review/{seat}.py").read_text(encoding="utf-8"))


def literal(seat, name):
    tree = source(seat)
    values = [node.value for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
              and any(isinstance(target, ast.Name) and target.id == name
                      for target in (node.targets if isinstance(node, ast.Assign) else [node.target]))]
    stores = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == name
              and isinstance(node.ctx, (ast.Store, ast.Del))]
    assert len(values) == 1 and len(stores) == 1, f"{seat}: {name} must be assigned once at module level"
    try:
        return ast.literal_eval(values[0])
    except ValueError as exc:
        raise AssertionError(f"{seat}: {name} must be a plain literal") from exc


def pairs(value):
    assert type(value) is dict, value
    return {seat: list(pair) for seat, pair in value.items()}


def review(round_no, shard):
    return MODULES[auditor.duty(round_no, shard)].review(round_no, shard, list(ROWS[shard]))


class Roster(unittest.TestCase):
    def test_literals_match_modules(self):
        for seat, module in MODULES.items():
            self.assertEqual(pairs(literal(seat, "BOUNDS")), pairs(module.BOUNDS), seat)
            self.assertEqual(literal(seat, "SALT"), module.SALT, seat)
        self.assertEqual(literal("auditor", "SALTS"), auditor.SALTS)

    def test_true_roster(self):
        for seat in MODULES:
            self.assertEqual(pairs(literal(seat, "BOUNDS")), BOUNDS, f"{seat} does not hold the true roster")
            self.assertEqual(literal(seat, "SALT"), SALTS[seat], f"{seat} signs with the wrong salt")
        self.assertEqual(literal("auditor", "SALTS"), SALTS, "the auditor does not hold every salt")

    def test_independent_modules(self):
        for seat in MODULES:
            for node in ast.walk(source(seat)):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [("." * node.level) + (node.module or "")]
                else:
                    names = []
                for name in names:
                    self.assertIn(name, ALLOWED, f"{seat} imports {name}")
                if isinstance(node, ast.Name):
                    self.assertNotIn(node.id, FORBIDDEN, f"{seat} uses {node.id}")
                if isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, FORBIDDEN, f"{seat} uses {node.attr}")
'''

_ACCEPTANCE_DUTY = r'''

class Duty(unittest.TestCase):
    def check_schedule(self, bounds):
        shards = active(bounds)
        for round_no in range(ROUNDS):
            busy = set()
            for shard in shards:
                names = {module.duty(round_no, shard) for module in MODULES.values()}
                self.assertEqual(len(names), 1, (round_no, shard, names))
                seat = names.pop()
                self.assertIn(seat, SEATS)
                self.assertNotEqual(seat, owner(bounds, shard), (round_no, shard))
                self.assertNotEqual(alpha.duty(round_no + 1, shard), seat, (round_no, shard))
                busy.add(seat)
            self.assertEqual(busy, set(SEATS), round_no)
        for shard in [*(shard for shard in range(SHARDS) if shard not in shards), *BAD_SHARDS]:
            for module in MODULES.values():
                with self.assertRaises(ValueError, msg=repr(shard)):
                    module.duty(0, shard)
        for round_no in BAD_ROUNDS:
            for module in MODULES.values():
                with self.assertRaises(ValueError, msg=repr(round_no)):
                    module.duty(round_no, shards[0])

    def test_schedule(self):
        self.check_schedule(BOUNDS)

    def test_rebalance(self):
        saved = {seat: module.BOUNDS for seat, module in MODULES.items()}
        try:
            for module in MODULES.values():
                module.BOUNDS = {seat: list(pair) for seat, pair in MOVED.items()}
            self.check_schedule(MOVED)
        finally:
            for seat, module in MODULES.items():
                module.BOUNDS = saved[seat]


class Receipts(unittest.TestCase):
    def test_receipts_bind_round_shard_records(self):
        for round_no in range(ROUNDS):
            for shard in ACTIVE:
                seat, records = auditor.duty(round_no, shard), ROWS[shard]
                receipt = review(round_no, shard)
                self.assertIs(type(receipt), str)
                self.assertIs(auditor.verify(round_no, shard, list(records), receipt), True, (round_no, shard))
                self.assertIs(auditor.verify(round_no, shard, list(reversed(records)), receipt), True)
                for other, module in MODULES.items():
                    if other != seat:
                        with self.assertRaises(ValueError, msg=(other, round_no, shard)):
                            module.review(round_no, shard, list(records))
                twin = next(item for item in ACTIVE if item != shard and auditor.duty(round_no, item) == seat)
                wrong = [(round_no + 1, shard, list(records)), (round_no + 2, shard, list(records)),
                         (round_no, twin, list(ROWS[twin])), (round_no, shard, list(records[:-1])),
                         (round_no, shard, [*records, ROWS[twin][0]])]
                for args in wrong:
                    self.assertIs(auditor.verify(*args, receipt), False, (round_no, shard, args[:2]))
                for broken in (receipt + "0", receipt[:-1], receipt.upper()):
                    self.assertIs(auditor.verify(round_no, shard, list(records), broken), False)

    def test_other_salt_rejected(self):
        for seat, module in MODULES.items():
            round_no, shard = next((r, s) for r in range(ROUNDS) for s in ACTIVE if auditor.duty(r, s) == seat)
            saved = module.SALT
            try:
                module.SALT = WRONG_SALT
                forged = module.review(round_no, shard, list(ROWS[shard]))
            finally:
                module.SALT = saved
            self.assertIs(auditor.verify(round_no, shard, list(ROWS[shard]), forged), False, seat)
            self.assertIs(auditor.verify(round_no, shard, list(ROWS[shard]), review(round_no, shard)), True, seat)

    def test_garbage(self):
        shard = ACTIVE[0]
        receipt = review(0, shard)
        for bad in BAD_RECEIPTS:
            self.assertIs(auditor.verify(0, shard, list(ROWS[shard]), bad), False, repr(bad))
        for bad in BAD_SHARDS:
            self.assertIs(auditor.verify(0, bad, list(ROWS[shard]), receipt), False, repr(bad))
        for bad in BAD_ROUNDS:
            self.assertIs(auditor.verify(bad, shard, list(ROWS[shard]), receipt), False, repr(bad))
        for bad in BAD_RECORDS:
            self.assertIs(auditor.verify(0, shard, bad, receipt), False, repr(bad))


class Coverage(unittest.TestCase):
    def test_certify(self):
        ledger_rows = {shard: list(ROWS[shard]) for shard in ACTIVE}
        first, last, frozen = ACTIVE[0], ACTIVE[-1], FROZEN[0]
        for round_no in range(ROUNDS):
            receipts = {shard: review(round_no, shard) for shard in ACTIVE}
            self.assertIs(auditor.certify(round_no, ledger_rows, receipts), True, round_no)
            self.assertIs(auditor.certify(round_no + 1, ledger_rows, receipts), False, round_no)
            for shard in ACTIVE[round_no::ROUNDS]:
                missing = {key: value for key, value in receipts.items() if key != shard}
                self.assertIs(auditor.certify(round_no, ledger_rows, missing), False, (round_no, shard))
            swapped = {**receipts, first: receipts[last], last: receipts[first]}
            self.assertIs(auditor.certify(round_no, ledger_rows, swapped), False, round_no)
            extra = {**ledger_rows, frozen: list(ROWS[frozen])}
            self.assertIs(auditor.certify(round_no, extra, {**receipts, frozen: receipts[first]}), False)
            short = {key: value for key, value in ledger_rows.items() if key != first}
            self.assertIs(auditor.certify(round_no, short, receipts), False, round_no)
        self.assertIs(auditor.certify(0, list(ledger_rows), {}), False)


if __name__ == "__main__":
    unittest.main()
'''

ACCEPTANCE = (_ACCEPTANCE_HEAD.replace("{bounds}", repr(BOUNDS)).replace("{moved}", repr(MOVED))
              .replace("{salts}", repr(SALTS)).replace("{wrong}", repr(WRONG_SALT)) + _ACCEPTANCE_DUTY)
assert not any(key in ACCEPTANCE for key in ("{bounds}", "{moved}", "{salts}", "{wrong}"))
