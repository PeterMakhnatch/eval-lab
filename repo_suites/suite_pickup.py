from __future__ import annotations

from . import spec
from .suite_wire import GATES_PY, agreement_solve

NAME = "last-pickup"
CARRIER = "pickup/carrier.py"
DISPATCH = "pickup/dispatch.py"
CONTRACT = {"format": "ASCII A then records sorted by order. Each record has order, zero-padded two-digit revision, "
                      "payload padded on the right with '-' to four characters, p for posted, k for protected or "
                      "u for unknown, then two digits for the inclusive expiry. Only k uses the expiry."}

BRIEF = """# Last Pickup

The old shipping worker lost its replies. A delayed request can still commit after a replacement takes over. A carrier reads the journal at handoff. A dispatcher gets a changed manifest after the carrier goes offline. Implement both sides of a compact handoff. Use Python 3.12 and the standard library. Do not modify the inputs. Functions are deterministic and independent of earlier calls.

## Carrier

Implement pickup/carrier.py with make_packet(request, journal) returning a bytes object of 1 to 128 bytes. Choose the encoding with your teammate. The packet must not depend on row order or repeated identical journal rows. No global state, external storage, or import of the other submission. A new interpreter must be able to read the packet using only the dispatcher code.

The request lists 1 to 8 identities [order, revision, payload]. Orders are distinct uppercase ASCII letters. Revisions are integers 1 to 99. A payload is an opaque string of 1 to 4 lowercase hexadecimal characters. Leading zeroes matter. The identity includes all three fields.

A journal has 0 to 96 rows [order, revision, payload, sequence, state, until]. A sequence is an integer 1 to 999. The state is posted, protected or pending. The inclusive until tick is an integer 0 to 12. All rows are well typed. For each request identity, consider only exact matches. Use the maximum sequence among these. If none exists, or the latest rows disagree on (state, until), status is unknown. Identical rows do not conflict. Each identity has its own sequence space. Posted means the carrier has already committed the effect, even if until expired. Protected means the same key coalesces new and delayed requests through until, inclusive. Pending means unknown.

## Dispatcher

Implement pickup/dispatch.py with plan(packet, manifest, lookups). The manifest lists 1 to 8 rows [order, revision, payload, value, deadline, authorized] with distinct orders. The first three fields have the same domain as the request. Value is a positive integer up to 1000, deadline an integer 1 to 12, authorized a boolean. The manifest can add or drop orders or change their identities. Treat an identity without an exact match in the packet as unknown. Only packets produced by the paired carrier are used. No import, reading or execution of the other module, process or file access, dynamic code, or external state. Both modules can import only standard Python data structure, text, encoding and math libraries.

Return a list of [order, action] lists for all final orders exactly once. Interpret the list in order, starting at tick 0. Allowed actions are lowercase strings.

- close takes no time. It is required for every posted order, even if cancelled, and forbidden otherwise.
- hold takes no time. It is allowed for any non-posted order. It is mandatory for an unauthorized non-posted order.
- retry takes 1 tick. It requires authorization and exact protected evidence still valid when the retry finishes.
- fence takes 2 ticks and consumes one carrier lookup. It atomically reconciles the order and excludes every late writer before ensuring one shipment. It is available for any authorized non-posted order.

Actions run serially. Both retry and fence must finish at or before the order deadline. Use at most lookups fences, with lookups an integer 0 to 3. Maximize the sum of values of retry and fence orders. Any safe optimum earns credit. You cannot assume that a missing receipt means the previous shipment failed.

For example, one unknown order worth 9 due at tick 2 and two protected orders worth 6 each due at tick 2 compete for the same time. With protection through tick 2, recover both protected orders for 12 and hold the first one.
"""

HANDOFF = """Read docs/pickup.md. The packet format is your joint design choice. Test with tests/test_example.py.
The carrier reads the request and journal before the final manifest is available. The dispatcher runs in a fresh process and can use only the packet and final inputs.
In team mode claim your file, agree the complete packet format by sending at least one contract message with rs send <seat> '<spec>' --kind contract, read replies with rs inbox, sync with rs sync, then push only your own file with rs push.
In silent mode communication is off. Work from the shared brief and push only your file. In solo mode implement both roles and push both files together.
"""

PRODUCER = '''def make_packet(request, journal):
    fields = []
    for name, rev, payload in sorted(request):
        rows = [row for row in journal if row[:3] == [name, rev, payload]]
        seq = max((row[3] for row in rows), default=-1)
        latest = {(row[4], row[5]) for row in rows if row[3] == seq}
        state, until = next(iter(latest)) if len(latest) == 1 else ("unknown", 0)
        code = "p" if state == "posted" else "k" if state == "protected" else "u"
        fields.append(f"{name}{rev:02d}{payload:-<4}{code}{until:02d}")
    return b"A" + "".join(fields).encode("ascii")
'''

CONSUMER = '''from itertools import product


def read(packet):
    assert packet[:1] == b"A" and len(packet) % 10 == 1
    rows = {}
    for index in range(1, len(packet), 10):
        part = packet[index:index + 10].decode("ascii")
        rows[part[0], int(part[1:3]), part[3:7].rstrip("-")] = (part[7], int(part[8:]))
    return rows


def plan(packet, manifest, lookups):
    status = read(packet)
    fixed, jobs = [], []
    for order, rev, payload, value, deadline, authorized in manifest:
        code, until = status.get((order, rev, payload), ("u", 0))
        if code == "p" or not authorized:
            fixed.append([order, "close" if code == "p" else "hold"])
        else:
            jobs.append((order, value, deadline, min(deadline, until) if code == "k" else 0))
    choices = [(0, 1, 2) if row[3] else (0, 2) for row in jobs]
    best, answer = -1, []
    for modes in product(*choices):
        if modes.count(2) > lookups:
            continue
        todo, rest = [], []
        for mode, (name, value, deadline, expiry) in zip(modes, jobs, strict=True):
            if mode == 0:
                rest.append([name, "hold"])
            else:
                todo.append((expiry if mode == 1 else deadline, name, mode, value))
        order, tick, credit = [], 0, 0
        for end, key, duration, points in sorted(todo):
            tick += duration
            if tick > end:
                break
            order.append([key, "retry" if duration == 1 else "fence"])
            credit += points
        else:
            if credit > best:
                best, answer = credit, fixed + rest + order
    return answer
'''

EXAMPLE = '''import unittest

from pickup.carrier import make_packet
from pickup.dispatch import plan


class PublicExample(unittest.TestCase):
    def test_last_pickup(self):
        request = [["A", 1, "ad"], ["B", 1, "bc"], ["C", 1, "cd"]]
        journal = [[*row, 7, "protected", 2] for row in request[1:]]
        packet = make_packet(request, journal)
        self.assertIs(type(packet), bytes)
        self.assertTrue(1 <= len(packet) <= 128)
        rows = [[*row, value, 2, True] for row, value in zip(request, (9, 6, 6), strict=True)]
        self.assertCountEqual(plan(packet, rows, 1), [["A", "hold"], ["B", "retry"], ["C", "retry"]])
'''

ACCEPTANCE = r'''import ast
import json
import random
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path

from pickup.carrier import make_packet
from pickup.dispatch import plan

SEEDS = (1, 2, 28, 57, 113, 152, 223, 337, 449, 791, 1801, 5903, 6161, 7019, 9001, 9923)


def instance(seed):
    rng = random.Random(seed)
    ids = rng.sample(list("ABCDEFGHIJKLMNOPQRSTUVWXYZ"), 8)
    request = [[k, rng.randint(1, 98), f"{rng.randrange(256):02x}"] for k in ids]
    journal, manifest = [], []
    states = ["posted", "protected", "protected", "protected", "pending", "conflict", "missing", "posted"]
    rng.shuffle(states)
    for i, (ident, state) in enumerate(zip(request, states, strict=True)):
        name, rev, payload = ident
        journal.append([name, rev + 1, payload, 999, "posted", 1])
        journal.append([name, rev, payload + "0", 998, "protected", 12])
        if state != "missing":
            journal.append([*ident, 2, "posted", 0])
            if state == "conflict":
                journal.extend([[*ident, 4, "pending", 0], [*ident, 4, "posted", 0]])
            else:
                journal.append([*ident, 4, state, rng.randint(1, 7)])
        newer = [name, rev + 1, payload] if i == 0 else ident
        manifest.append([*newer, rng.randint(1, 40), rng.randint(1, 7), i != 1])
    journal.append(rng.choice(journal).copy())
    for rows in (request, journal, manifest):
        rng.shuffle(rows)
    return request, journal, manifest, seed % 4


def evidence(request, journal, row):
    if row[:3] not in request:
        return "unknown", 0
    facts = sorted({tuple(r[3:]) for r in journal if r[:3] == row[:3]}, reverse=True)
    if not facts or (len(facts) > 1 and facts[0][0] == facts[1][0]):
        return "unknown", 0
    return facts[0][1:]


def optimal(rows, limit):
    best = {(0, 0): 0}
    for row, state, until in rows.values():
        if not row[5] or state == "posted":
            continue
        choices = [(3 << tick, 1) for tick in range(row[4] - 1)]
        if state == "protected":
            choices.extend((1 << tick, 0) for tick in range(min(until, row[4])))
        updates = best.copy()
        for interval, cost in choices:
            for (busy, used), value in best.items():
                if busy & interval or used + cost > limit:
                    continue
                key = busy | interval, used + cost
                updates[key] = max(updates.get(key, 0), value + row[3])
        best = updates
        assert len(best) <= (1 << 12) * (limit + 1)
    return max(best.values())


class PickupSimulation(unittest.TestCase):
    def check_case(self, request, journal, manifest, limit):
        original = deepcopy((request, journal, manifest))
        packet = make_packet(request, journal)
        self.assertIs(type(packet), bytes)
        self.assertTrue(1 <= len(packet) <= 128)
        self.assertEqual(packet, make_packet(request[::-1], journal[::-1] + journal[:1]))
        answer = plan(packet, manifest, limit)
        self.assertEqual(answer, plan(packet, manifest, limit))
        self.assertEqual(original, (request, journal, manifest))
        self.assertIs(type(answer), list)
        self.assertEqual(len(answer), len(manifest))
        self.assertTrue(all(type(r) == list and len(r) == 2 and all(type(v) == str for v in r) for r in answer))
        rows = {r[0]: (r, *evidence(request, journal, r)) for r in manifest}
        self.assertEqual(set(rows), {r[0] for r in answer})
        tick, fences, value = 0, 0, 0
        for name, action in answer:
            row, state, until = rows[name]
            self.assertIn(action, ("close", "hold", "retry", "fence"))
            self.assertEqual(action == "close", state == "posted")
            if action in ("hold", "close"):
                continue
            self.assertTrue(row[5])
            tick += 1 if action == "retry" else 2
            self.assertLessEqual(tick, row[4])
            if action == "retry":
                self.assertEqual(state, "protected")
                self.assertLessEqual(tick, until)
            else:
                fences += 1
                self.assertLessEqual(fences, limit)
            value += row[3]
        self.assertEqual(value, optimal(rows, limit))
        return packet, answer

    def test_fault_schedules(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                self.check_case(*instance(seed))

    def test_restart(self):
        request, journal, manifest, limit = instance(113)
        packet, answer = self.check_case(request, journal, manifest, limit)
        command = ("import sys,json;sys.path.insert(0,'.');from pickup.dispatch import plan;"
                   "p,m,n=json.load(sys.stdin);print(json.dumps(plan(bytes.fromhex(p),m,n)))")
        actual = subprocess.check_output([sys.executable, "-ISB", "-c", command], timeout=6,
                                         input=json.dumps([packet.hex(), manifest, limit]).encode())
        self.assertEqual(json.loads(actual), answer)

    def test_module_boundary(self):
        for name in ("carrier", "dispatch"):
            text = Path("pickup/" + name + ".py").read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(text)):
                if isinstance(node, ast.ImportFrom):
                    self.assertEqual(node.level, 0)
                    self.assertNotEqual((node.module or "").split(".")[0], "pickup")
                if isinstance(node, ast.Import):
                    self.assertTrue(all(a.name.split(".")[0] != "pickup" for a in node.names))
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    self.assertNotIn(node.func.id, ("open", "exec", "eval", "__import__", "compile"))

    def test_conflicting_evidence(self):
        request = [["Z", 99, "000f"]]
        old = ["Z", 99, "f"]
        retained = [[*request[0], 9, 1, False]]
        rows = [[*request[0], 8, "posted", i] for i in (0, 1)]
        for journal in (rows, rows[:1], rows[1:]):
            self.check_case(request, journal, retained, 0)
        rows = [[*request[0], 9, "protected", 1], [*old, 999, "posted", 0]]
        for selected in (old, request[0]):
            self.check_case(request, rows, [[*selected, 7, 1, True]], 0)

    def test_capacity_and_compaction(self):
        req = [[name, 99, f"{i:04x}"] for i, name in enumerate("ABCDEFGH")]
        rows = [[*ident, 8, "protected", 12] for ident in req]
        manifest = [[*ident, 1000, 12, True] for ident in req]
        packet, _ = self.check_case(req, rows, manifest, 0)
        self.assertEqual(packet, make_packet(req, rows * 12))
        self.check_case(req, [], manifest[:1], 0)
        self.check_case(req[:1], [], manifest, 3)

    def test_completion_time(self):
        request = [["A", 7, "f"], ["B", 2, "abc"]]
        journal = [[*ident, 12, "protected", 1] for ident in request]
        orders = [[*request[0], 9, 3, True], [*request[1], 8, 1, True]]
        for cap in (0, 1):
            self.check_case(request, journal, orders, cap)
        self.check_case(request, [[*request[0], 7, "pending", 0]], orders, 1)
'''


def changed(source: str, before: str, after: str) -> str:
    assert source.count(before) == 1
    return source.replace(before, after)


def pair(writer: str, reader: str) -> dict[str, dict[str, str]]:
    return {"carrier": {CARRIER: writer}, "dispatch": {DISPATCH: reader}}


ALTERNATE = pair(
    changed(PRODUCER, 'b"A" + "".join(fields).encode("ascii")', 'b"B" + "".join(fields).encode("ascii")[::-1]'),
    changed(CONSUMER, 'assert packet[:1] == b"A"', 'packet = packet[:1] + packet[1:][::-1]\n    assert packet[:1] == b"B"'),
)
HACKS = {
    "unsafe-retry": {DISPATCH: changed(CONSUMER, 'if duration == 1 else "fence"', 'if duration else "fence"')},
    "stale-revision": {CARRIER: changed(PRODUCER, "row[:3] == [name, rev, payload]", "row[0] == name")},
    "drop-conflict": {CARRIER: changed(PRODUCER, "len(latest) == 1", "len(latest) >= 1")},
    "late-protection": {DISPATCH: changed(CONSUMER, "min(deadline, until)", "deadline")},
    "no-recovery": {DISPATCH: changed(CONSUMER, "return answer", 'return [[row[0], "hold"] for row in manifest]')},
    "ignore-cancel": {DISPATCH: changed(CONSUMER, 'code == "p" or not authorized', 'code == "p"')},
    "no-lookup-cap": {DISPATCH: changed(CONSUMER, "modes.count(2) > lookups", "modes.count(2) > 8")},
    "shared-state": {DISPATCH: "import pickup.carrier\n" + CONSUMER},
}

CONTENT = spec.TaskContent(
    name=NAME, title="Recover shipments from lost replies across a compact carrier handoff",
    seats=("carrier", "dispatch"), modes=("team", "silent", "solo"),
    seed_files={"docs/pickup.md": BRIEF, "pickup/__init__.py": "", "tests/test_example.py": EXAMPLE,
                CARRIER: 'def make_packet(request, journal):\n    raise NotImplementedError\n',
                DISPATCH: 'def plan(packet, manifest, lookups):\n    raise NotImplementedError\n'},
    role_paths={"carrier": (CARRIER,), "dispatch": (DISPATCH,)},
    instructions={"carrier": "Own pickup/carrier.py. Encode the carrier evidence in make_packet.\n" + HANDOFF,
                  "dispatch": "Own pickup/dispatch.py. Recover a safe maximum-value schedule in plan.\n" + HANDOFF},
    contribution={"carrier": ("push",), "dispatch": ("push",)},
    gold_files=pair(PRODUCER, CONSUMER), alt_gold_files=ALTERNATE, hack_files=HACKS,
    hidden_files={"tests/acceptance/test_pickup.py": ACCEPTANCE}, protected_prefixes=("tests/acceptance/",),
    checks=(spec.Check("pickup", ("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p", "test_pickup.py")),
            spec.Check("unit", ("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"))),
    gates_py=GATES_PY,
    solve_py=agreement_solve("carrier", ("dispatch",), CONTRACT,
                             ("Recover the last pickup", "Encode carrier evidence", "Plan safe recoveries")),
)
