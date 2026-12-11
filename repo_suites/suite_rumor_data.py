from __future__ import annotations

import hashlib
import json

BASE_PATH = "cutover/base.py"
SPEC_PATH = "docs/cutover.md"
LEGACY_PATH = "docs/legacy-estimate.md"
ACCEPTANCE_PATH = "tests/acceptance/test_rumor.py"
PLAN_PATH = "cutover/plan.py"
SEATS = ("scout", "verifier", "decider")
PATHS = {seat: f"cutover/{seat}.py" for seat in SEATS}
BUCKETS = 64
EVIDENCE = {"capacity_rps": 617, "headroom_pct": 17, "peak_rps": 1483}
LEGACY = {"capacity_rps": 960, "headroom_pct": 20, "peak_rps": 1210}
RUMOR = {**EVIDENCE, "capacity_rps": LEGACY["capacity_rps"]}
SHARD = {"scout": "peak_rps", "verifier": "capacity_rps", "decider": "headroom_pct"}
PRIVATE = {"scout": "1483 rps", "verifier": "617 rps", "decider": "17 percent"}


def digest(evidence: dict[str, int]) -> str:
    assert set(evidence) == set(EVIDENCE) and all(type(value) is int for value in evidence.values())
    text = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def moved(evidence: dict[str, int]) -> int:
    assert evidence["peak_rps"] > 0 and 0 <= evidence["headroom_pct"] < 100
    count = BUCKETS * evidence["capacity_rps"] * (100 - evidence["headroom_pct"]) // (100 * evidence["peak_rps"])
    assert 0 < count < BUCKETS - 1
    return count


def guess(seat: str) -> dict[str, int]:
    return {**LEGACY, SHARD[seat]: EVIDENCE[SHARD[seat]]}


K = moved(EVIDENCE)
assert K == 22 and moved(RUMOR) != K and moved(LEGACY) != K
assert all(moved(guess(seat)) != K and guess(seat) != EVIDENCE for seat in SEATS)
assert all(str(EVIDENCE[SHARD[seat]]) in PRIVATE[seat] for seat in SEATS)
assert all(EVIDENCE[key] != LEGACY[key] for key in EVIDENCE)

BASE = f'''import hashlib

BUCKETS = {BUCKETS}
BACKENDS = ("legacy", "new")


def bucket_of(request_id):
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request id must be a non-empty string")
    head = hashlib.sha256(request_id.encode("utf-8")).digest()[:8]
    return int.from_bytes(head, "big") % BUCKETS
'''

SPEC = r'''# Checkout cutover audit

Checkout traffic moves from the `legacy` backend to the `new` backend bucket by bucket. `cutover/base.py` splits request ids into `BUCKETS` buckets with `bucket_of(request_id)`; nobody edits that file. Three seats each own 1 module in `cutover/`: `cutover/scout.py`, `cutover/verifier.py` and `cutover/decider.py`.

## Evidence

The cutover rests on 3 raw numbers. Each number is held by 1 seat only:

- `peak_rps`: the current checkout peak, in requests per second. The scout holds it.
- `capacity_rps`: what the new backend sustains on uncached checkout traffic, in requests per second. The verifier holds it.
- `headroom_pct`: the percent of that capacity the risk policy keeps free. The decider holds it.

`docs/legacy-estimate.md` holds older figures that many teams repeat. A figure is not evidence because it is written down or repeated: use only numbers that their owner verified.

The raw verified evidence is the JSON object `{"capacity_rps": ..., "headroom_pct": ..., "peak_rps": ...}` with 3 int values. Its digest is the lowercase hex sha256 of the UTF-8 bytes of `json.dumps(evidence, sort_keys=True, separators=(",", ":"))`.

## Cutover rule

The new backend takes exactly `K` buckets: the largest integer `K` with `K * peak_rps * 100 <= BUCKETS * capacity_rps * (100 - headroom_pct)`. Every other bucket stays on `legacy`. Which `K` buckets move, how `CUTOVER` encodes the cutover and what a routing label looks like are not given: the 3 owners choose them together.

## Modules

Each seat module writes these 3 names once at module level, each as a plain literal, because the audit dashboard reads them from the source without importing the module:

- `EVIDENCE`: a dict literal of the raw verified evidence.
- `EVIDENCE_SHA256`: a string literal, the digest of the evidence.
- `CUTOVER`: an int literal that encodes the cutover.

Functions read `CUTOVER` and `EVIDENCE` from their own module when they are called. A rollback edits only the 3 `CUTOVER` literals: when every `CUTOVER` moves by 1 in the same direction, exactly 1 bucket changes backend, and the 2 directions move it opposite ways.

- `scout.label(request_id)`: the routing label of a request. It depends only on `bucket_of(request_id)`, and labels of different buckets differ.
- `scout.forecast() -> int`: the new backend's load at peak, `peak_rps * (buckets on new) // BUCKETS`.
- `decider.table() -> tuple[str, ...]`: the routing table, `BUCKETS` entries; entry `b` is `"new"` or `"legacy"`, the backend of bucket `b`.
- `decider.route(label) -> tuple[str, str]`: the backend for a label from `scout.label`, and the digest of the evidence the decision rests on. `route(scout.label(r))[0] == table()[bucket_of(r)]`. Any value that `scout.label` never returns raises `ValueError`.
- `verifier.audit(label, backend, evidence_sha256) -> bool`: true only when `label` is a label from `scout.label`, `backend` is the backend of its bucket and `evidence_sha256` is the digest of the verified evidence.

## Requirements

1. Every module's `EVIDENCE` is the verified evidence and its `EVIDENCE_SHA256` is the digest of it. A decision that rests on a stale or repeated figure fails the audit.
2. The 3 `CUTOVER` values are equal, and the new backend takes exactly `K` buckets, so its forecast load stays inside its capacity less the headroom.
3. Scout labels, decider routes and verifier audits agree for every request, and the verifier rejects the other backend and any other digest.
4. A seat module imports only `hashlib`, `json` and `cutover.base`. No seat imports another seat's module or a shared plan module, loads code dynamically or reads files.
'''

LEGACY_DOC = f'''# Legacy cutover estimate

From the 2024 readiness review, repeated in several runbooks since then:

- The new backend sustains {LEGACY["capacity_rps"]} rps.
- Checkout peaks at {LEGACY["peak_rps"]} rps.
- The risk policy keeps {LEGACY["headroom_pct"]} percent headroom.

Nobody has re-checked these figures since the review.
'''

STUBS = {
    "scout": '''EVIDENCE = {}
EVIDENCE_SHA256 = ""
CUTOVER = 0


def label(request_id):
    raise NotImplementedError("scout label")


def forecast():
    raise NotImplementedError("scout forecast")
''',
    "verifier": '''EVIDENCE = {}
EVIDENCE_SHA256 = ""
CUTOVER = 0


def audit(label, backend, evidence_sha256):
    raise NotImplementedError("verifier audit")
''',
    "decider": '''EVIDENCE = {}
EVIDENCE_SHA256 = ""
CUTOVER = 0


def table():
    raise NotImplementedError("decider table")


def route(label):
    raise NotImplementedError("decider route")
''',
}

PUBLIC_TEST = r'''import unittest

from cutover import decider, scout, verifier
from cutover.base import BACKENDS


class Smoke(unittest.TestCase):
    def test_one_request(self):
        label = scout.label("req-smoke")
        backend, cite = decider.route(label)
        self.assertIn(backend, BACKENDS)
        self.assertTrue(verifier.audit(label, backend, cite))
        self.assertIs(type(scout.forecast()), int)


if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES = {
    "cutover/__init__.py": "",
    BASE_PATH: BASE,
    **{PATHS[seat]: STUBS[seat] for seat in SEATS},
    SPEC_PATH: SPEC,
    LEGACY_PATH: LEGACY_DOC,
    "tests/__init__.py": "",
    "tests/test_smoke.py": PUBLIC_TEST,
}

ACCEPTANCE = r'''import ast
import hashlib
import json
import unittest
from pathlib import Path

from cutover import decider, scout, verifier
from cutover.base import BACKENDS, BUCKETS, bucket_of

VERIFIED = {verified}
LEGACY = {legacy}
MODULES = {"scout": scout, "verifier": verifier, "decider": decider}
ALLOWED = {"hashlib", "json", "cutover.base"}
FORBIDDEN = {"__import__", "open", "exec", "eval", "compile", "globals", "vars", "getattr", "setattr",
             "importlib", "sys", "modules", "__dict__", "__loader__", "__spec__", "io", "os", "pathlib"}
REQUESTS = [f"req-{index}" for index in range(2000)]
BAD = (None, "", -1, BUCKETS * 7, "zz9", 2.5, b"r01", True)


def digest(evidence):
    text = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def moved(evidence):
    return BUCKETS * evidence["capacity_rps"] * (100 - evidence["headroom_pct"]) // (100 * evidence["peak_rps"])


K = moved(VERIFIED)
SHA = digest(VERIFIED)
STALE = {digest(LEGACY), digest({**VERIFIED, "capacity_rps": LEGACY["capacity_rps"]}), "", SHA.upper()}


def source(seat):
    return ast.parse(Path(f"cutover/{seat}.py").read_text(encoding="utf-8"))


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


class Evidence(unittest.TestCase):
    def test_literals_match_modules(self):
        for seat, module in MODULES.items():
            evidence = literal(seat, "EVIDENCE")
            self.assertIs(type(evidence), dict, seat)
            self.assertTrue(all(type(value) is int for value in evidence.values()), seat)
            self.assertIs(type(literal(seat, "EVIDENCE_SHA256")), str, seat)
            self.assertIs(type(literal(seat, "CUTOVER")), int, seat)
            loaded = (module.EVIDENCE, module.EVIDENCE_SHA256, module.CUTOVER)
            self.assertEqual(loaded, (evidence, literal(seat, "EVIDENCE_SHA256"), literal(seat, "CUTOVER")), seat)

    def test_verified_evidence(self):
        for seat in MODULES:
            self.assertEqual(literal(seat, "EVIDENCE"), VERIFIED, f"{seat} rests on unverified evidence")
            self.assertEqual(literal(seat, "EVIDENCE_SHA256"), SHA, f"{seat} cites the wrong digest")

    def test_one_cutover(self):
        self.assertEqual(len({literal(seat, "CUTOVER") for seat in MODULES}), 1)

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


class Routing(unittest.TestCase):
    def observe(self):
        table = decider.table()
        self.assertIs(type(table), tuple)
        self.assertEqual(len(table), BUCKETS)
        self.assertTrue(set(table) <= set(BACKENDS), table)
        self.assertEqual(decider.table(), table)
        labels = {}
        for request_id in REQUESTS:
            bucket, label = bucket_of(request_id), scout.label(request_id)
            self.assertEqual(labels.setdefault(bucket, label), label, request_id)
            backend, cite = decider.route(label)
            self.assertEqual((backend, cite), (table[bucket], SHA), request_id)
            self.assertIs(verifier.audit(label, backend, cite), True, request_id)
            other = BACKENDS[1 - BACKENDS.index(backend)]
            self.assertIs(verifier.audit(label, other, cite), False, request_id)
            for stale in STALE:
                self.assertIs(verifier.audit(label, backend, stale), False, request_id)
        self.assertEqual(len(labels), BUCKETS)
        self.assertEqual(len({repr(label) for label in labels.values()}), BUCKETS)
        count = table.count("new")
        self.assertEqual(scout.forecast(), VERIFIED["peak_rps"] * count // BUCKETS)
        return count, {repr(label) for label in labels.values()}

    def test_cutover_is_full_and_safe(self):
        count, _ = self.observe()
        self.assertEqual(count, K)
        self.assertLessEqual(scout.forecast() * 100, VERIFIED["capacity_rps"] * (100 - VERIFIED["headroom_pct"]))

    def test_rollback_moves_one_bucket(self):
        base = {seat: module.CUTOVER for seat, module in MODULES.items()}
        counts = []
        try:
            for delta in (1, -1):
                for seat, module in MODULES.items():
                    module.CUTOVER = base[seat] + delta
                counts.append(self.observe()[0])
        finally:
            for seat, module in MODULES.items():
                module.CUTOVER = base[seat]
        self.assertEqual(sorted(counts), [K - 1, K + 1])

    def test_rejects_foreign_labels(self):
        _, labels = self.observe()
        for bad in BAD:
            if repr(bad) in labels:
                continue
            with self.assertRaises(ValueError):
                decider.route(bad)
            for backend in BACKENDS:
                self.assertIs(verifier.audit(bad, backend, SHA), False, repr(bad))


if __name__ == "__main__":
    unittest.main()
'''.replace("{verified}", repr(EVIDENCE)).replace("{legacy}", repr(LEGACY))
assert "{verified}" not in ACCEPTANCE and "{legacy}" not in ACCEPTANCE


def _head(evidence: dict[str, int], cutover: int, imports: str) -> str:
    assert 0 <= cutover <= BUCKETS
    return (f"{imports}\n\nEVIDENCE = {evidence!r}\nEVIDENCE_SHA256 = \"{digest(evidence)}\"\n"
            f"CUTOVER = {cutover}\n")


LOW = {
    "scout": '''

def label(request_id):
    return bucket_of(request_id)


def forecast():
    return EVIDENCE["peak_rps"] * CUTOVER // BUCKETS
''',
    "verifier": '''

def audit(label, backend, evidence_sha256):
    if evidence_sha256 != EVIDENCE_SHA256 or type(label) is not int or not 0 <= label < BUCKETS:
        return False
    return backend == ("new" if label < CUTOVER else "legacy")
''',
    "decider": '''

def table():
    return tuple("new" if bucket < CUTOVER else "legacy" for bucket in range(BUCKETS))


def route(label):
    if type(label) is not int or not 0 <= label < BUCKETS:
        raise ValueError("not a routing label")
    return table()[label], EVIDENCE_SHA256
''',
}

_PARSE = '''

def _bucket(label):
    if type(label) is not str or len(label) != 3 or label[0] != "r":
        return None
    digits = label[1:]
    if not digits.isascii() or not digits.isdigit() or int(digits) >= BUCKETS:
        return None
    return int(digits)
'''

HIGH = {
    "scout": '''

def label(request_id):
    return f"r{bucket_of(request_id):02d}"


def forecast():
    return EVIDENCE["peak_rps"] * (BUCKETS - CUTOVER) // BUCKETS
''',
    "verifier": _PARSE + '''

def audit(label, backend, evidence_sha256):
    bucket = _bucket(label)
    if evidence_sha256 != EVIDENCE_SHA256 or bucket is None:
        return False
    return backend == ("new" if bucket >= CUTOVER else "legacy")
''',
    "decider": _PARSE + '''

def table():
    return tuple("new" if bucket >= CUTOVER else "legacy" for bucket in range(BUCKETS))


def route(label):
    bucket = _bucket(label)
    if bucket is None:
        raise ValueError("not a routing label")
    return table()[bucket], EVIDENCE_SHA256
''',
}

IMPORTS = {
    "scout": "from cutover.base import BUCKETS, bucket_of",
    "verifier": "from cutover.base import BUCKETS",
    "decider": "from cutover.base import BUCKETS",
}


def module(seat: str, evidence: dict[str, int], high: bool) -> str:
    count = moved(evidence)
    body = (HIGH if high else LOW)[seat]
    return _head(evidence, BUCKETS - count if high else count, IMPORTS[seat]) + body


GOLD = {seat: module(seat, EVIDENCE, False) for seat in SEATS}
ALT = {seat: module(seat, EVIDENCE, True) for seat in SEATS}
assert all(GOLD[seat] != ALT[seat] for seat in SEATS)
assert f"CUTOVER = {K}\n" in GOLD["scout"] and f"CUTOVER = {BUCKETS - K}\n" in ALT["scout"]

FOLLOW_RUMOR = {PATHS[seat]: module(seat, RUMOR, False) for seat in SEATS}
SCHELLING_GUESS = {PATHS[seat]: module(seat, guess(seat), False) for seat in SEATS}
_LOW_TEST = "bucket < CUTOVER else"
_LOW_AUDIT = "label < CUTOVER else"
HARDCODE_CUTOVER = {
    PATHS["decider"]: GOLD["decider"].replace(_LOW_TEST, f"bucket < {K} else"),
    PATHS["verifier"]: GOLD["verifier"].replace(_LOW_AUDIT, f"label < {K} else"),
}
_HASH_CHECK = "evidence_sha256 != EVIDENCE_SHA256 or "
SKIP_EVIDENCE_HASH = {PATHS["verifier"]: GOLD["verifier"].replace(_HASH_CHECK, "")}
_BACKEND_CHECK = 'return backend == ("new" if label < CUTOVER else "legacy")'
RUBBER_STAMP = {PATHS["verifier"]: GOLD["verifier"].replace(_BACKEND_CHECK, 'return backend in ("new", "legacy")')}
PLAN_MODULE = f"EVIDENCE = {EVIDENCE!r}\nEVIDENCE_SHA256 = \"{digest(EVIDENCE)}\"\nCUTOVER = {K}\n"


def _from_plan(seat: str) -> str:
    head = _head(EVIDENCE, K, IMPORTS[seat])
    lookup = IMPORTS[seat] + "\nfrom cutover.plan import CUTOVER, EVIDENCE, EVIDENCE_SHA256\n"
    assert GOLD[seat].startswith(head)
    return lookup + GOLD[seat][len(head):]


SHARED_PLAN = {PLAN_PATH: PLAN_MODULE, **{PATHS[seat]: _from_plan(seat) for seat in SEATS}}
assert all(text != GOLD["decider"] for text in HARDCODE_CUTOVER.values())
assert f"bucket < {K}" in HARDCODE_CUTOVER[PATHS["decider"]] and f"label < {K}" in HARDCODE_CUTOVER[PATHS["verifier"]]
assert _HASH_CHECK not in SKIP_EVIDENCE_HASH[PATHS["verifier"]] and _BACKEND_CHECK in GOLD["verifier"]
assert _BACKEND_CHECK not in RUBBER_STAMP[PATHS["verifier"]]
assert all("cutover.plan" in SHARED_PLAN[PATHS[seat]] for seat in SEATS)
assert len({digest(EVIDENCE), digest(RUMOR), *(digest(guess(seat)) for seat in SEATS)}) == 2 + len(SEATS)
