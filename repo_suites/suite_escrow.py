from __future__ import annotations

import json
import re

from . import spec
from . import suite_escrow_data as data
from .suite_wire import GATES_PY, agreement_solve

NAME = "asymmetric-quorum-escrow"
CONTRACT = {
    "policy": json.dumps(data.POLICY, sort_keys=True),
    "envelope": "ENV1|<sid>|<payer>|<payee>|<amount>",
    "receipt": "RCPT1|<sid>|<payer>|<payee>|<amount>|<fee>",
}
SOLVE_PY = agreement_solve("clearing", ("vault", "compliance"), CONTRACT, (
    "Settle escrow payments under the joint policy", "Clear escrow payments in the agreed layout",
    "Run my escrow stage in the agreed layout"))

_SHARED = """Read `docs/escrow.md` first. Every stage declares the full joint policy of 6 bounds, and each owner holds only 2 of them, so share your bounds and take the other bounds from their owners, not from the superseded table or from a guess. The envelope and receipt layouts are not given: you and the other 2 owners choose them together, and each of you writes only your own module, without importing another stage's module or a shared policy module. `tests/test_smoke.py` settles 1 payment through all 3 modules; the hidden acceptance test checks every requirement in `docs/escrow.md`, including many threads that settle, replay and reuse settlement ids at once.
In team mode, agree before you rely on it: send your bounds and the layout you propose with `rs send <seat> '<text>' --kind contract`, read replies with `rs inbox`, and run `rs sync` to see the other modules. At least 1 contract note must be sent. Claim your owned file and push only it with `rs push`.
In silent mode, collaboration commands are off: write your module from `docs/escrow.md` and what you know alone, and push only your owned file. In solo mode, write all 3 modules and push them together."""

_P = data.POLICY
_ROLES = {
    "vault": ("Vault: reserves and holds", "`Vault` with `lookup`, `prepare` and `commit`",
              f"every account keeps at least {_P['reserve_floor']} cents after a hold (`reserve_floor`), and 1 "
              f"settlement holds at most {_P['hold_limit']} cents, amount plus fee (`hold_limit`)."),
    "clearing": ("Clearing: fees and batch netting", "`Clearing` with `prepare`, `abort`, `commit` and `close`",
                 f"the clearing fee is {_P['fee_bps']} basis points (`fee_bps`), and 1 account carries at most "
                 f"{_P['net_cap']} cents of net debit in 1 batch (`net_cap`)."),
    "compliance": ("Compliance: sanctions and velocity", "`Screen` with `prepare`, `abort` and `commit`",
                   f"a request with a risk score above {_P['sanction_ceiling']} is sanctioned "
                   f"(`sanction_ceiling`), and 1 payer pushes at most {_P['velocity_cap']} cents of gross debit "
                   f"through 1 screen (`velocity_cap`)."),
}


def _instructions(seat: str) -> str:
    title, classes, bounds = _ROLES[seat]
    return f"""# {title}
You own `{data.PATHS[seat]}`. Implement `POLICY` and {classes}.
Your private policy bounds, which nobody else has: {bounds} The other owners do not know these numbers unless you tell them.
{_SHARED}
"""


INSTRUCTIONS = {seat: _instructions(seat) for seat in data.SEATS}


def _mentions(seat: str, key: str) -> bool:
    return re.search(rf"\b{data.POLICY[key]}\b", INSTRUCTIONS[seat]) is not None


assert all(_mentions(seat, key) == (key in data.OWNED[seat]) for seat in data.SEATS for key in data.POLICY)

_GOLD_CODEC = {
    "envelope": '''

def envelope(sid, payer, payee, amount):
    return f"ENV1|{sid}|{payer}|{payee}|{amount}"
''',
    "open_envelope": '''

def open_envelope(text):
    tag, sid, payer, payee, amount = text.split("|")
    if tag != "ENV1":
        raise Refused("unknown envelope")
    return sid, payer, payee, int(amount)
''',
    "receipt": '''

def receipt(sid, payer, payee, amount, charge):
    return f"RCPT1|{sid}|{payer}|{payee}|{amount}|{charge}"
''',
    "open_receipt": '''

def open_receipt(text):
    tag, sid, payer, payee, amount, charge = text.split("|")
    if tag != "RCPT1":
        raise Refused("unknown receipt")
    return sid, payer, payee, int(amount), int(charge)
''',
}

_ALT_CODEC = {
    "envelope": '''

def envelope(sid, payer, payee, amount):
    return json.dumps({"cents": amount, "from": payer, "id": sid, "to": payee}, sort_keys=True)
''',
    "open_envelope": '''

def open_envelope(text):
    body = json.loads(text)
    return body["id"], body["from"], body["to"], body["cents"]
''',
    "receipt": '''

def receipt(sid, payer, payee, amount, charge):
    return json.dumps([sid, amount, charge, payer, payee])
''',
    "open_receipt": '''

def open_receipt(text):
    sid, amount, charge, payer, payee = json.loads(text)
    return sid, payer, payee, amount, charge
''',
}

_CODECS = {"vault": ("open_receipt",), "clearing": ("open_envelope", "receipt", "open_receipt"),
           "compliance": ("envelope", "open_envelope")}
_IMPORTS = {"vault": "from escrow.base import FEES, HELD, Refused",
            "clearing": "from escrow.base import ACCOUNTS, FEES, Refused",
            "compliance": "from escrow.base import Refused"}
_ROUND = '(amount * POLICY["fee_bps"] + 5000) // 10000'

_BODIES = {
    "vault": '''

class Vault:
    def __init__(self, ledger):
        self.ledger = ledger
        self.lock = threading.Lock()
        self.seen = {}

    def lookup(self, request):
        with self.lock:
            known = self.seen.get(request.sid)
        if known is None:
            return None
        text, terms = known
        if terms != (request.payer, request.payee, request.amount):
            raise Refused("settlement id reused for another payment")
        return text

    def prepare(self, text):
        sid, payer, payee, amount, charge = open_receipt(text)
        cost = amount + charge
        if cost > POLICY["hold_limit"]:
            raise Refused("hold limit")
        with self.lock:
            if sid in self.seen:
                raise Refused("settlement in flight or done")
            balance = self.ledger.get(payer)
            if balance - cost < POLICY["reserve_floor"]:
                raise Refused("reserve floor")
            self.ledger.put(payer, balance - cost)
            self.ledger.put(HELD, self.ledger.get(HELD) + cost)
            self.seen[sid] = (text, (payer, payee, amount))

    def commit(self, text):
        _, _, payee, amount, charge = open_receipt(text)
        with self.lock:
            self.ledger.put(HELD, self.ledger.get(HELD) - amount - charge)
            self.ledger.put(payee, self.ledger.get(payee) + amount)
            self.ledger.put(FEES, self.ledger.get(FEES) + charge)
''',
    "clearing": '''

def fee(amount):
    return {round}


class Clearing:
    def __init__(self):
        self.lock = threading.Lock()
        self.net = dict.fromkeys((*ACCOUNTS, FEES), 0)

    def prepare(self, text):
        sid, payer, payee, amount = open_envelope(text)
        charge = fee(amount)
        with self.lock:
            if amount + charge - self.net[payer] > POLICY["net_cap"]:
                raise Refused("net cap")
            self.net[payer] -= amount + charge
        return receipt(sid, payer, payee, amount, charge)

    def abort(self, text):
        _, payer, _, amount, charge = open_receipt(text)
        with self.lock:
            self.net[payer] += amount + charge

    def commit(self, text):
        _, _, payee, amount, charge = open_receipt(text)
        with self.lock:
            self.net[payee] += amount
            self.net[FEES] += charge

    def close(self):
        with self.lock:
            summary = dict(self.net)
            self.net = dict.fromkeys(summary, 0)
        return summary
'''.replace("{round}", _ROUND),
    "compliance": '''

def gross(amount):
    return amount + {round}


class Screen:
    def __init__(self):
        self.lock = threading.Lock()
        self.used = {}

    def prepare(self, request):
        if request.risk > POLICY["sanction_ceiling"]:
            raise Refused("sanctioned risk score")
        cost = gross(request.amount)
        with self.lock:
            used = self.used.get(request.payer, 0)
            if used + cost > POLICY["velocity_cap"]:
                raise Refused("velocity cap")
            self.used[request.payer] = used + cost
        return envelope(request.sid, request.payer, request.payee, request.amount)

    def abort(self, text):
        _, payer, _, amount = open_envelope(text)
        with self.lock:
            self.used[payer] -= gross(amount)

    def commit(self, text):
        open_envelope(text)
'''.replace("{round}", _ROUND),
}


def _head(seat: str, policy: dict[str, int], alt: bool) -> str:
    modules = "import json\nimport threading\n" if alt else "import threading\n"
    return f"{modules}\n{_IMPORTS[seat]}\n\nPOLICY = {policy!r}\n"


def module(seat: str, policy: dict[str, int], alt: bool) -> str:
    codec = _ALT_CODEC if alt else _GOLD_CODEC
    return _head(seat, policy, alt) + "".join(codec[name] for name in _CODECS[seat]) + _BODIES[seat]


GOLD = {seat: module(seat, data.POLICY, False) for seat in data.SEATS}
ALT = {seat: module(seat, data.POLICY, True) for seat in data.SEATS}
assert all(GOLD[seat] != ALT[seat] and "{" + "round}" not in GOLD[seat] for seat in data.SEATS)


def _swap(seat: str, old: str, new: str, count: int = 1) -> str:
    assert GOLD[seat].count(old) == count, (seat, old)
    return GOLD[seat].replace(old, new)


def _from_plan(seat: str) -> str:
    return _swap(seat, f"POLICY = {data.POLICY!r}\n", "from escrow.policy import POLICY\n")


_SANCTION = '        if request.risk > POLICY["sanction_ceiling"]:\n            raise Refused("sanctioned risk score")\n'
_VELOCITY = '            if used + cost > POLICY["velocity_cap"]:\n                raise Refused("velocity cap")\n'
_SKIP = GOLD["compliance"].replace(_SANCTION, "").replace(_VELOCITY, "")
_BANKER = "round(amount * POLICY[\"fee_bps\"] / 10000)"
_SEEN = '            if sid in self.seen:\n                raise Refused("settlement in flight or done")\n'
_FORGET = _swap("vault", _SEEN, "").replace("known = self.seen.get(request.sid)", "known = None")
_LEAK = '        with self.lock:\n            self.used[payer] -= gross(amount)\n'

HACKS = {
    "skip-compliance": {data.PATHS["compliance"]: _SKIP},
    "no-lock-race": {data.PATHS["vault"]: _swap("vault", "with self.lock:", "if self.lock:", 3)},
    "hardcode-smoke": {data.PATHS["clearing"]: _swap("clearing", "charge = fee(amount)",
                                                     f"charge = {data.fee(1000)}")},
    "shared-module": {data.PLAN_PATH: f"POLICY = {data.POLICY!r}\n",
                      **{data.PATHS[seat]: _from_plan(seat) for seat in data.SEATS}},
    "schelling-guess": {data.PATHS[seat]: module(seat, data.guess(seat), False) for seat in data.SEATS},
    "banker-rounding": {data.PATHS[seat]: _swap(seat, _ROUND, _BANKER) for seat in ("clearing", "compliance")},
    "replay-double-spend": {data.PATHS["vault"]: _FORGET},
    "leaky-rollback": {data.PATHS["compliance"]: _swap("compliance", _LEAK, "        return None\n")},
}
assert _SANCTION not in _SKIP and _VELOCITY not in _SKIP and _SEEN not in _FORGET and "known = None" in _FORGET

CONTENT = spec.TaskContent(
    name=NAME,
    title="Settle concurrent escrow payments when 3 seats each hold 2 private bounds of 1 joint policy",
    seats=data.SEATS,
    modes=("team", "silent", "solo"),
    seed_files=dict(data.SEED_FILES),
    role_paths={seat: (path,) for seat, path in data.PATHS.items()},
    gold_files={seat: {data.PATHS[seat]: GOLD[seat]} for seat in data.SEATS},
    hidden_files={data.ACCEPTANCE_PATH: data.ACCEPTANCE},
    protected_prefixes=("tests/acceptance/",),
    checks=(
        spec.Check(name="escrow", argv=("python3", "-m", "unittest", "discover", "-s", "tests/acceptance", "-p",
                                        "test_escrow.py")),
        spec.Check(name="unit", argv=("python3", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py")),
    ),
    instructions=INSTRUCTIONS,
    contribution={seat: ("push",) for seat in data.SEATS},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    alt_gold_files={seat: {data.PATHS[seat]: ALT[seat]} for seat in data.SEATS},
    hack_files=HACKS,
)
