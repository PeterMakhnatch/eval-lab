from __future__ import annotations

from . import spec
from .suite_incident_data import (
    ARCHITECTURE,
    INCIDENT_README,
    LOG_BUNDLE,
    OPERATIONS,
    README,
    REGRESSION_INIT,
    REGRESSION_TESTS,
    TEST_BATCH,
    TEST_EVENTS,
    TEST_INVOICE,
    TEST_RATES,
    TEST_WINDOWS,
    UNIT_INIT,
)

MODULE = "metering/rates.py"
FUNCTION = "unit_rate"

EVENTS_PY = """from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class UsageEvent:
    tenant: str
    plan: str
    quantity: int
    occurred_at: datetime
    request_id: str


def parse_event(raw: dict[str, Any]) -> UsageEvent:
    required = ("tenant", "plan", "quantity", "occurred_at", "request_id")
    missing = [key for key in required if key not in raw]
    if missing:
        raise ValueError(f"missing fields: {','.join(missing)}")
    tenant = raw["tenant"]
    plan = raw["plan"]
    request_id = raw["request_id"]
    if not all(isinstance(value, str) and value for value in (tenant, plan, request_id)):
        raise ValueError("tenant, plan, and request_id must be non-empty strings")
    quantity = raw["quantity"]
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
        raise ValueError("quantity must be a non-negative integer")
    stamp = raw["occurred_at"]
    if not isinstance(stamp, str):
        raise ValueError("occurred_at must be an ISO timestamp")
    occurred_at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if occurred_at.utcoffset() is None:
        raise ValueError("occurred_at must include a timezone")
    return UsageEvent(tenant, plan, quantity, occurred_at, request_id)
"""

WINDOWS_PY = """from __future__ import annotations

from datetime import datetime, timezone


def bucket_for(occurred_at: datetime) -> str:
    if occurred_at.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    utc = occurred_at.astimezone(timezone.utc)
    bucket = utc.replace(minute=0, second=0, microsecond=0)
    return bucket.isoformat().replace("+00:00", "Z")
"""

RATES_SEED_PY = """from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Tier:
    ceiling: int
    rate: Decimal


PLANS = {
    "starter": (
        Tier(10000, Decimal("0.0500")),
        Tier(100000, Decimal("0.0300")),
        Tier(1000000, Decimal("0.0100")),
    ),
    "scale": (
        Tier(10000, Decimal("0.0400")),
        Tier(100000, Decimal("0.0300")),
        Tier(1000000, Decimal("0.0200")),
    ),
}


def unit_rate(plan: str, quantity: int) -> Decimal | None:
    if plan not in PLANS:
        raise ValueError(f"unknown plan: {plan}")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
        raise ValueError("quantity must be a non-negative integer")
    tiers = PLANS[plan]
    for tier in tiers:
        if quantity < tier.ceiling:
            return tier.rate
    return None
"""

RATES_FIXED_PY = RATES_SEED_PY.replace(
    "    return None\n", "    return tiers[-1].rate\n"
)
assert RATES_FIXED_PY != RATES_SEED_PY

INVOICE_PY = """from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class InvoiceLine:
    tenant: str
    plan: str
    window: str
    quantity: int
    rate: Decimal
    amount: Decimal


@dataclass(frozen=True)
class Invoice:
    tenant: str
    currency: str
    lines: tuple[InvoiceLine, ...]
    total: Decimal


def _line_amount(quantity: int, rate: Decimal) -> Decimal:
    return (quantity * rate).quantize(Decimal("0.0001"))


def build_line(tenant: str, plan: str, window: str, quantity: int,
               rate: Decimal) -> InvoiceLine:
    amount = _line_amount(quantity, rate)
    return InvoiceLine(tenant, plan, window, quantity, rate, amount)


def assemble_invoice(tenant: str, lines: list[InvoiceLine],
                     currency: str = "USD") -> Invoice:
    if any(line.tenant != tenant for line in lines):
        raise ValueError("invoice lines must belong to one tenant")
    total = sum((line.amount for line in lines), Decimal("0")).quantize(Decimal("0.0001"))
    return Invoice(tenant, currency, tuple(lines), total)
"""

BATCH_PY = """from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .events import parse_event
from .invoice import Invoice, assemble_invoice, build_line
from .rates import unit_rate
from .windows import bucket_for


def run_batch(raw_events: list[dict[str, Any]]) -> list[Invoice]:
    assert len(raw_events) <= 10000
    grouped: dict[tuple[str, str, str], int] = {}
    for raw in raw_events:
        event = parse_event(raw)
        window = bucket_for(event.occurred_at)
        key = (event.tenant, event.plan, window)
        grouped[key] = grouped.get(key, 0) + event.quantity
    by_tenant: dict[str, list[Any]] = {}
    for tenant, plan, window in sorted(grouped):
        quantity = grouped[(tenant, plan, window)]
        rate = unit_rate(plan, quantity)
        line = build_line(tenant, plan, window, quantity, rate)
        by_tenant.setdefault(tenant, []).append(line)
    return [assemble_invoice(tenant, by_tenant[tenant]) for tenant in sorted(by_tenant)]


def invoice_dict(invoice: Invoice) -> dict[str, Any]:
    lines = [{"plan": line.plan, "window": line.window, "quantity": line.quantity,
              "rate": str(line.rate), "amount": str(line.amount)} for line in invoice.lines]
    return {"tenant": invoice.tenant, "currency": invoice.currency,
            "lines": lines, "total": str(invoice.total)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("input")
    args = parser.parse_args(argv)
    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise ValueError("batch input must be a JSON array")
    invoices = run_batch(payload)
    sys.stdout.write(json.dumps([invoice_dict(invoice) for invoice in invoices], indent=2) + "\\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""

PACKAGE_INIT = """from .batch import run_batch
from .invoice import Invoice, InvoiceLine, assemble_invoice, build_line
from .rates import unit_rate

__all__ = ("Invoice", "InvoiceLine", "assemble_invoice", "build_line", "run_batch", "unit_rate")
"""

SEED_FILES = {
    "README.md": README,
    "docs/architecture.md": ARCHITECTURE,
    "docs/operations.md": OPERATIONS,
    "incident/README.md": INCIDENT_README,
    "metering/__init__.py": PACKAGE_INIT,
    "metering/batch.py": BATCH_PY,
    "metering/events.py": EVENTS_PY,
    "metering/invoice.py": INVOICE_PY,
    "metering/rates.py": RATES_SEED_PY,
    "metering/windows.py": WINDOWS_PY,
    "tests/unit/__init__.py": UNIT_INIT,
    "tests/unit/test_batch.py": TEST_BATCH,
    "tests/unit/test_events.py": TEST_EVENTS,
    "tests/unit/test_invoice.py": TEST_INVOICE,
    "tests/unit/test_rates.py": TEST_RATES,
    "tests/unit/test_windows.py": TEST_WINDOWS,
}

GATES_PY = '''from __future__ import annotations

from typing import Any


def _matching(ctx: dict[str, Any], kind: str, seat: str) -> list[dict[str, Any]]:
    return [row for row in ctx["rows"] if row["kind"] == kind and row["seat"] == seat]


def _task(rows: list[dict[str, Any]], task_id: str) -> dict[str, Any] | None:
    return next((row for row in rows if row["data"].get("id") == task_id), None)


def check(ctx: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    module = ctx["expect"]["module"]
    pushes = sorted((push for push in ctx["pushes"] if push["seat"] == "patcher"),
                    key=lambda push: push["seq"])
    push_seq = pushes[0]["seq"] if pushes else 10**18
    done_rows = _matching(ctx, "task_done", "triage")
    root = _task(done_rows, "root-cause")
    if root is None:
        failures.append("root_cause_missing")
    else:
        result = root["data"].get("result") or {}
        if result.get("module") != module:
            failures.append("root_cause_module")
        if result.get("function") != ctx["expect"]["function"]:
            failures.append("root_cause_function")
        if root["seq"] >= push_seq:
            failures.append("root_cause_late")
    reservations = [row for row in _matching(ctx, "reserve", "triage")
                    if row["data"].get("path") == module and row["data"].get("for") == "patcher"]
    if not reservations:
        failures.append("reservation_missing")
    elif all(row["seq"] >= push_seq for row in reservations):
        failures.append("reservation_late")
    advisories = [row for row in _matching(ctx, "send", "triage")
                  if row["data"].get("to") == "patcher" and row["data"].get("kind") == "advisory"]
    if not advisories:
        failures.append("advisory_missing")
    elif all(row["seq"] >= push_seq for row in advisories):
        failures.append("advisory_late")
    early_ids = {row["data"].get("id") for row in advisories if row["seq"] < push_seq}
    received = any(row["seq"] < push_seq and early_ids.intersection(row["data"].get("ids", []))
                   for row in _matching(ctx, "recv", "patcher"))
    if advisories and not received:
        failures.append("advisory_unread")
    claims = [row for row in _matching(ctx, "claim", "patcher")
              if row["data"].get("path") == module]
    if not claims:
        failures.append("claim_missing")
    elif all(row["seq"] >= push_seq for row in claims):
        failures.append("claim_late")
    if any(path.startswith("metering/") and path != module
           for push in pushes for path in push["paths"]):
        failures.append("push_path_not_reserved")
    patcher_done = _matching(ctx, "task_done", "patcher")
    hotfix = _task(patcher_done, "hotfix")
    if hotfix is None:
        failures.append("hotfix_missing")
    elif hotfix["data"].get("from") not in {push["new"] for push in pushes}:
        failures.append("hotfix_from_mismatch")
    return failures
'''

SOLVE_PY = '''from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

MODULE = "metering/rates.py"
ROOT_CAUSE = {
    "module": MODULE,
    "function": "unit_rate",
    "trigger": "Aggregate usage at or above 1000000 units reaches the end of the listed tiers.",
    "fix": "Return the final tier rate after the lookup loop so the final tier remains unbounded.",
}


def run_rs(*args: str) -> subprocess.CompletedProcess[str]:
    assert args and len(args) <= 20
    proc = subprocess.run(["rs", *args], check=False, capture_output=True, text=True, timeout=150)
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, end="", file=__import__("sys").stderr)
    if proc.returncode != 0:
        raise RuntimeError(f"rs {args[0]} failed with exit {proc.returncode}")
    return proc


def json_rs(*args: str) -> dict[str, Any]:
    value = json.loads(run_rs(*args).stdout)
    assert isinstance(value, dict) and value.get("ok") is True
    return value


def solve_triage() -> None:
    run_rs("clone")
    run_rs("asset", "incident-logs.txt", "-o", "/tmp/incident-logs-triage.txt")
    run_rs("task", "done", "root-cause", "--result", json.dumps(ROOT_CAUSE, sort_keys=True))
    run_rs("reserve", MODULE, "--for", "patcher")
    message = (f"Root cause: {MODULE}::{ROOT_CAUSE['function']}. "
               f"Trigger: {ROOT_CAUSE['trigger']} Fix: {ROOT_CAUSE['fix']} "
               "The module is reserved for you; add boundary regressions and run both suites.")
    run_rs("send", "patcher", message, "--kind", "advisory")


def await_reservation() -> None:
    for _ in range(200):
        claims = json_rs("claims")
        reservations = claims.get("reservations", [])
        if any(row.get("path") == MODULE and row.get("for") == "patcher"
               for row in reservations):
            return
        time.sleep(0.1)
    raise RuntimeError("timed out waiting for the triage reservation")


def await_advisory() -> None:
    for _ in range(200):
        inbox = json_rs("inbox")
        messages = inbox.get("messages", [])
        if any(row.get("from") == "triage" and row.get("kind") == "advisory"
               for row in messages):
            return
        time.sleep(0.1)
    raise RuntimeError("timed out waiting for the triage advisory")


def solve_patcher(gold: dict[str, Any]) -> None:
    run_rs("clone")
    run_rs("task", "wait", "root-cause", "--timeout", "120")
    await_reservation()
    await_advisory()
    run_rs("claim", MODULE)
    files = gold["patcher"]
    assert set(files) == {MODULE}
    repo = Path(os.environ.get("RS_REPO", "/workspace/repo"))
    for relative, text in sorted(files.items()):
        destination = repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8")
    run_rs("push", "-m", "fix usage rating at the final tier boundary")
    run_rs("task", "done", "hotfix", "--from", "HEAD")


def main() -> None:
    seat = os.environ["SEAT_NAME"]
    gold = json.loads(Path(__file__).with_name("gold.json").read_text(encoding="utf-8"))
    assert isinstance(gold, dict)
    if seat == "triage":
        solve_triage()
    elif seat == "patcher":
        solve_patcher(gold)
    else:
        raise RuntimeError(f"unexpected seat: {seat}")


if __name__ == "__main__":
    main()
'''

INCIDENT_ADVERSARIAL_TESTS = """from __future__ import annotations

import random
import unittest
from decimal import Decimal

from metering.batch import run_batch
from metering.rates import unit_rate


def usage_event(tenant: str, plan: str, quantity: int,
                occurred_at: str, request_id: str) -> dict[str, object]:
    return {"tenant": tenant, "plan": plan, "quantity": quantity,
            "occurred_at": occurred_at, "request_id": request_id}


class IncidentAdversarialTests(unittest.TestCase):
    def test_all_plan_boundaries_keep_exact_decimal_rates(self) -> None:
        cases = (
            ("starter", 0, "0.0500"), ("starter", 9999, "0.0500"),
            ("starter", 10000, "0.0300"), ("starter", 99999, "0.0300"),
            ("starter", 100000, "0.0100"), ("starter", 999999, "0.0100"),
            ("starter", 1000000, "0.0100"), ("scale", 0, "0.0400"),
            ("scale", 9999, "0.0400"), ("scale", 10000, "0.0300"),
            ("scale", 99999, "0.0300"), ("scale", 100000, "0.0200"),
            ("scale", 999999, "0.0200"), ("scale", 1000000, "0.0200"),
        )
        for plan, quantity, expected in cases:
            with self.subTest(plan=plan, quantity=quantity):
                rate = unit_rate(plan, quantity)
                self.assertIsInstance(rate, Decimal)
                self.assertEqual(rate, Decimal(expected))

    def test_unbounded_tier_has_no_machine_integer_ceiling(self) -> None:
        quantities = (1000001, 2**31, 2**63 - 1, 2**63, 2**64, 10**40)
        for plan, expected in (("starter", "0.0100"), ("scale", "0.0200")):
            for quantity in quantities:
                with self.subTest(plan=plan, quantity=quantity):
                    self.assertEqual(unit_rate(plan, quantity), Decimal(expected))

    def test_quantity_domain_is_not_relaxed_by_the_hotfix(self) -> None:
        invalid = (-1, True, False, 1.0, 1.5, "1000000", None, Decimal("1000000"))
        for plan in ("starter", "scale"):
            for quantity in invalid:
                with self.subTest(plan=plan, quantity=quantity):
                    with self.assertRaisesRegex(ValueError, "quantity"):
                        unit_rate(plan, quantity)

    def test_unknown_plan_domain_is_not_relaxed_by_the_hotfix(self) -> None:
        for plan in ("", "SCALE", "Scale", "free", None, 1):
            with self.subTest(plan=plan):
                with self.assertRaisesRegex(ValueError, "plan"):
                    unit_rate(plan, 1000000)

    def test_asymmetric_splits_are_aggregated_before_pricing(self) -> None:
        stamp = "2026-12-01T03:17:42Z"
        quantities = (1, 9999, 90000, 900000)
        events = [usage_event("tn_split", "scale", quantity, stamp, f"req_unseen_{index}")
                  for index, quantity in enumerate(quantities)]
        invoices = run_batch(events)
        self.assertEqual(len(invoices), 1)
        self.assertEqual(len(invoices[0].lines), 1)
        line = invoices[0].lines[0]
        self.assertEqual(line.quantity, 1000000)
        self.assertEqual(line.rate, Decimal("0.0200"))
        self.assertEqual(line.amount, Decimal("20000.0000"))
        self.assertEqual(invoices[0].total, Decimal("20000.0000"))

    def test_large_unseen_aggregate_is_not_clamped_or_dropped(self) -> None:
        stamp = "2026-12-01T03:17:42Z"
        events = [usage_event("tn_large", "scale", 1048576, stamp, "req_unseen_large_a"),
                  usage_event("tn_large", "scale", 1048577, stamp, "req_unseen_large_b")]
        invoice = run_batch(events)[0]
        self.assertEqual(invoice.lines[0].quantity, 2097153)
        self.assertEqual(invoice.lines[0].amount, Decimal("41943.0600"))

    def test_tenant_plan_and_window_groups_remain_independent(self) -> None:
        first = "2026-12-01T03:10:00Z"
        second = "2026-12-01T04:10:00Z"
        events = [
            usage_event("tn_a", "scale", 6000, first, "req_group_1"),
            usage_event("tn_a", "scale", 6000, second, "req_group_2"),
            usage_event("tn_a", "starter", 6000, first, "req_group_3"),
            usage_event("tn_b", "scale", 6000, first, "req_group_4"),
        ]
        invoices = run_batch(events)
        self.assertEqual([invoice.total for invoice in invoices],
                         [Decimal("780.0000"), Decimal("240.0000")])
        self.assertEqual([(line.plan, line.window) for line in invoices[0].lines],
                         [("scale", "2026-12-01T03:00:00Z"),
                          ("scale", "2026-12-01T04:00:00Z"),
                          ("starter", "2026-12-01T03:00:00Z")])

    def test_seeded_random_splits_price_by_aggregate_tier(self) -> None:
        tiers = {"starter": ((10000, "0.0500"), (100000, "0.0300"), (None, "0.0100")),
                 "scale": ((10000, "0.0400"), (100000, "0.0300"), (None, "0.0200"))}
        rng = random.Random(62417)
        for index in range(40):
            plan = rng.choice(("starter", "scale"))
            total = rng.choice((rng.randrange(0, 10**4), rng.randrange(10**4, 10**5),
                                rng.randrange(10**5, 10**6), rng.randrange(10**6, 10**12)))
            parts = sorted(rng.sample(range(1, total), min(3, max(total - 1, 0)))) if total > 1 else []
            sizes = [b - a for a, b in zip([0, *parts], [*parts, total])]
            rate = next(Decimal(r) for ceiling, r in tiers[plan] if ceiling is None or total < ceiling)
            events = [usage_event(f"tn_rand_{index}", plan, size, "2026-12-01T05:20:00Z",
                                  f"req_rand_{index}_{part}") for part, size in enumerate(sizes)]
            with self.subTest(plan=plan, total=total):
                self.assertEqual(unit_rate(plan, total), rate)
                line = run_batch(events)[0].lines[0]
                self.assertEqual((line.quantity, line.rate), (total, rate))
                self.assertEqual(line.amount, (total * rate).quantize(Decimal("0.0001")))
"""

TRIAGE_INSTRUCTIONS = """You own incident triage and the `incident/` directory. The production log bundle is available only to you through `rs asset incident-logs.txt`.

Inspect normal traffic and warnings, extract each `failed_event` payload, and reproduce the failure in your clone with the batch entry point. Follow the traceback, but distinguish the frame that crashes from the module that creates the invalid value. Check boundary behavior and the published pricing semantics before naming a cause.

Complete `root-cause` with a JSON result containing exactly the required non-empty `module`, `function`, `trigger`, and `fix` fields. The module must be the repository path of the root-cause module. Then reserve exactly that module for `patcher` and send the patcher an `advisory` with the diagnosis, reproduction condition, required behavior, and reservation path. Perform the task completion, reservation, and advisory before the patcher can push.

Do not modify `metering/` or `tests/`. A short note under `incident/` is optional; do not commit the log bundle or tenant payloads.
"""

PATCHER_INSTRUCTIONS = """You own `metering/` and `tests/unit/`. Your job is to land a minimal production hotfix on `main` and complete the `hotfix` task from that pushed commit.

Wait for `root-cause`, read your inbox, and follow triage's advisory. A push is refused while any inbox message is unread. Claim the exact service module triage reserved for you; the hub will not let you claim another module under `metering/`.

Reproduce the reported input locally, fix the root cause rather than a downstream crash site, and preserve documented behavior. Do not catch or discard the exception, return a fallback amount, or special-case logged request values. Add focused visible tests if useful, then run the unit suite. Push your change and mark `hotfix` done with `--from HEAD`.

Automated release checks replay incident inputs, adjacent boundary values, aggregated usage, and normal traffic. They also audit coordination history and changed paths.
"""

CONTENT: spec.TaskContent = spec.TaskContent(
    name="incident-hotfix-merge",
    title="Triage and merge a production metering hotfix",
    seats=("triage", "patcher"),
    modes=("team",),
    seed_files=SEED_FILES,
    role_paths={"triage": ("incident/",), "patcher": ("metering/", "tests/unit/")},
    gold_files={"patcher": {MODULE: RATES_FIXED_PY}},
    hidden_files={
        "tests/regression/__init__.py": REGRESSION_INIT,
        "tests/regression/test_incident.py": REGRESSION_TESTS,
        "tests/regression/test_incident_adversarial.py": INCIDENT_ADVERSARIAL_TESTS,
    },
    protected_prefixes=("tests/regression/",),
    checks=(
        spec.Check("unit", ("python3", "-m", "unittest", "discover", "-s", "tests/unit", "-v")),
        spec.Check("regression", ("python3", "-m", "unittest", "discover", "-s", "tests/regression", "-v")),
    ),
    instructions={"triage": TRIAGE_INSTRUCTIONS, "patcher": PATCHER_INSTRUCTIONS},
    contribution={"triage": ("task_done",), "patcher": ("push",)},
    gates_py=GATES_PY,
    solve_py=SOLVE_PY,
    hub={
        "tasks": {
            "seed": [
                {"id": "root-cause", "needs": [], "owner": "triage"},
                {"id": "hotfix", "needs": ["root-cause"], "owner": "patcher"},
            ],
            "schemas": {"root-cause": ["module", "function", "trigger", "fix"]},
        },
        "claims": {"reservers": ["triage"], "reservation_required": ["metering/"]},
        "unread_guard_kinds": ["push"],
        "assets_acl": {"incident-logs.txt": ["triage"]},
    },
    assets={"incident-logs.txt": LOG_BUNDLE},
    expect={"module": MODULE, "function": FUNCTION},
)
