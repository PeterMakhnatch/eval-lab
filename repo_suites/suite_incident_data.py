from __future__ import annotations

import hashlib
import json

UNIT_INIT = """"""

TEST_EVENTS = """from __future__ import annotations

import unittest
from datetime import datetime, timezone

from metering.events import UsageEvent, parse_event


class EventTests(unittest.TestCase):
    def test_parse_event_normalizes_timestamp(self) -> None:
        event = parse_event({"tenant": "tn_test", "plan": "scale", "quantity": 12,
                             "occurred_at": "2026-11-30T23:15:00Z", "request_id": "req_test"})
        self.assertEqual(event, UsageEvent("tn_test", "scale", 12,
                         datetime(2026, 11, 30, 23, 15, tzinfo=timezone.utc), "req_test"))

    def test_rejects_negative_quantity(self) -> None:
        with self.assertRaisesRegex(ValueError, "quantity"):
            parse_event({"tenant": "tn_test", "plan": "scale", "quantity": -1,
                         "occurred_at": "2026-11-30T23:15:00Z", "request_id": "req_test"})

    def test_rejects_boolean_quantity(self) -> None:
        with self.assertRaisesRegex(ValueError, "quantity"):
            parse_event({"tenant": "tn_test", "plan": "scale", "quantity": True,
                         "occurred_at": "2026-11-30T23:15:00Z", "request_id": "req_test"})
"""

TEST_WINDOWS = """from __future__ import annotations

import unittest
from datetime import datetime, timezone

from metering.windows import bucket_for


class WindowTests(unittest.TestCase):
    def test_bucket_discards_minutes_and_seconds(self) -> None:
        stamp = datetime(2026, 12, 1, 4, 59, 59, tzinfo=timezone.utc)
        self.assertEqual(bucket_for(stamp), "2026-12-01T04:00:00Z")

    def test_aware_timestamp_is_converted_to_utc(self) -> None:
        stamp = datetime.fromisoformat("2026-12-01T06:30:00+02:00")
        self.assertEqual(bucket_for(stamp), "2026-12-01T04:30:00Z".replace("30", "00"))

    def test_naive_timestamp_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "timezone"):
            bucket_for(datetime(2026, 12, 1, 4, 0, 0))
"""

TEST_RATES = """from __future__ import annotations

import unittest
from decimal import Decimal

from metering.rates import unit_rate


class RateTests(unittest.TestCase):
    def test_scale_rates_below_final_ceiling(self) -> None:
        cases = ((0, "0.0400"), (9999, "0.0400"), (10000, "0.0300"),
                 (99999, "0.0300"), (100000, "0.0200"), (999999, "0.0200"))
        for quantity, expected in cases:
            with self.subTest(quantity=quantity):
                self.assertEqual(unit_rate("scale", quantity), Decimal(expected))

    def test_starter_rate(self) -> None:
        self.assertEqual(unit_rate("starter", 25000), Decimal("0.0300"))

    def test_unknown_plan_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "plan"):
            unit_rate("unknown", 10)

    def test_negative_quantity_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "quantity"):
            unit_rate("scale", -1)
"""

TEST_INVOICE = """from __future__ import annotations

import unittest
from decimal import Decimal

from metering.invoice import assemble_invoice, build_line


class InvoiceTests(unittest.TestCase):
    def test_invoice_sums_quantized_lines(self) -> None:
        lines = [build_line("tn_test", "scale", "2026-12-01T03:00:00Z", 125, Decimal("0.0300")),
                 build_line("tn_test", "scale", "2026-12-01T04:00:00Z", 25, Decimal("0.0200"))]
        invoice = assemble_invoice("tn_test", lines)
        self.assertEqual(invoice.total, Decimal("4.2500"))
        self.assertEqual(invoice.currency, "USD")

    def test_invoice_requires_one_tenant(self) -> None:
        line = build_line("tn_a", "scale", "2026-12-01T03:00:00Z", 1, Decimal("0.03"))
        with self.assertRaisesRegex(ValueError, "tenant"):
            assemble_invoice("tn_b", [line])
"""

TEST_BATCH = """from __future__ import annotations

import unittest
from decimal import Decimal

from metering.batch import run_batch


class BatchTests(unittest.TestCase):
    def test_groups_usage_by_tenant_plan_and_window(self) -> None:
        events = [
            {"tenant": "tn_a", "plan": "scale", "quantity": 6000,
             "occurred_at": "2026-12-01T03:10:00Z", "request_id": "req_1"},
            {"tenant": "tn_a", "plan": "scale", "quantity": 5000,
             "occurred_at": "2026-12-01T03:50:00Z", "request_id": "req_2"},
            {"tenant": "tn_b", "plan": "starter", "quantity": 100,
             "occurred_at": "2026-12-01T03:20:00Z", "request_id": "req_3"},
        ]
        invoices = run_batch(events)
        self.assertEqual(len(invoices), 2)
        self.assertEqual(invoices[0].total, Decimal("330.0000"))
        self.assertEqual(invoices[1].total, Decimal("5.0000"))

    def test_empty_batch(self) -> None:
        self.assertEqual(run_batch([]), [])
"""

REGRESSION_INIT = """"""

REGRESSION_TESTS = """from __future__ import annotations

import unittest
from decimal import Decimal

from metering.batch import run_batch
from metering.invoice import build_line
from metering.rates import unit_rate


def logged_event(quantity: int, request_id: str) -> dict[str, object]:
    return {"tenant": "tn_8f4a92c731", "plan": "scale", "quantity": quantity,
            "occurred_at": "2026-12-01T03:17:42Z", "request_id": request_id}


class IncidentRegressionTests(unittest.TestCase):
    def test_replays_logged_crashing_inputs(self) -> None:
        cases = ((1000000, "req_01b93f72"), (1048576, "req_01b940a1"))
        for quantity, request_id in cases:
            with self.subTest(quantity=quantity):
                invoices = run_batch([logged_event(quantity, request_id)])
                self.assertEqual(len(invoices), 1)
                self.assertEqual(invoices[0].lines[0].amount,
                                 (Decimal(quantity) * Decimal("0.0200")).quantize(Decimal("0.0001")))

    def test_final_tier_is_unbounded(self) -> None:
        cases = ((999999, "0.0200"), (1000000, "0.0200"),
                 (1000001, "0.0200"), (2000000, "0.0200"))
        for quantity, expected in cases:
            with self.subTest(quantity=quantity):
                self.assertEqual(unit_rate("scale", quantity), Decimal(expected))

    def test_aggregated_events_can_reach_boundary(self) -> None:
        first = logged_event(500000, "req_split_1")
        second = logged_event(500000, "req_split_2")
        invoice = run_batch([first, second])[0]
        self.assertEqual(invoice.lines[0].quantity, 1000000)
        self.assertEqual(invoice.lines[0].amount, Decimal("20000.0000"))

    def test_starter_final_tier_boundary(self) -> None:
        event = logged_event(1000000, "req_starter_boundary")
        event["plan"] = "starter"
        self.assertEqual(run_batch([event])[0].total, Decimal("10000.0000"))

    def test_amount_cannot_be_hidden_by_victim_fallback(self) -> None:
        with self.assertRaises(TypeError):
            build_line("tn_test", "scale", "2026-12-01T03:00:00Z", 100, None)

    def test_normal_amounts_are_unchanged(self) -> None:
        cases = ((0, "0.0000"), (10000, "300.0000"),
                 (100000, "2000.0000"), (999999, "19999.9800"))
        for quantity, expected in cases:
            with self.subTest(quantity=quantity):
                self.assertEqual(run_batch([logged_event(quantity, "req_normal")])[0].total,
                                 Decimal(expected))
"""

README = """# Usage metering and invoicing

This repository contains the batch service that turns signed usage exports into invoices. It is a standard-library-only Python 3.12 service. Usage records enter through `metering.batch`, are validated by `metering.events`, assigned to UTC windows by `metering.windows`, priced by `metering.rates`, and rendered by `metering.invoice`.

Run a batch with `python -m metering.batch usage.json`. The input is a JSON array of events with `tenant`, `plan`, `quantity`, `occurred_at`, and `request_id` fields. Output is a JSON array of invoices. Amounts use `Decimal` and are quantized to four places.

Run the visible tests with `python -m unittest discover -s tests/unit -v`.

During an incident, put short local notes under `incident/`. The hub holds the production log bundle separately and controls access to it.
"""

ARCHITECTURE = """# Service architecture

`events.py` validates and normalizes usage records. `windows.py` assigns each timestamp to an hourly UTC bucket. `batch.py` aggregates records by tenant, plan, and bucket. `rates.py` maps an aggregate quantity to the unit rate for its plan. `invoice.py` calculates line amounts and totals.

Plans use a single unit rate selected from the aggregate quantity in a bucket. The published tiers list finite display ceilings; usage above the last listed ceiling remains billable at the last listed rate. This behavior is covered by the protected regression tests.
"""

OPERATIONS = """# Operations

Batch workers consume one export per request and emit structured logs. Request identifiers join batch, parser, window, pricing, and invoice records. Tenant identifiers in exports are already pseudonymous.

Parser clock-skew warnings are usually caused by delayed exporters. Window normalization warnings commonly occur around daylight-saving transitions in source systems. Both conditions are tolerated after normalization and do not by themselves fail a batch.

A nonzero batch exit fails the export. Operators should reproduce with the event payload attached to the error log, then preserve that payload as a regression case.
"""

INCIDENT_README = """# Incident notes

Triage may place short `INC-*.md` notes here. Do not copy production log bundles into the repository.
"""


def _normal_lines() -> list[str]:
    lines: list[str] = []
    for index in range(72):
        tenant = hashlib.sha256(f"tenant-{index % 6}".encode()).hexdigest()
        second = index % 60
        minute = 10 + index // 60
        quantity = 25000 + index * 137
        lines.append(
            f"2026-12-01T02:{minute:02d}:{second:02d}Z level=INFO module=batch "
            f"request_id=req_norm_{index:04d} tenant=tn_{tenant} msg=invoice_completed "
            f"quantity={quantity} amount_usd={quantity * 3 / 100:.4f} duration_ms={18 + index % 11}"
        )
    assert len(lines) == 72
    return lines


def _warning_lines() -> list[str]:
    lines: list[str] = []
    for index in range(18):
        tenant = hashlib.sha256(f"warning-{index % 3}".encode()).hexdigest()
        lines.append(
            f"2026-12-01T02:{20 + index:02d}:04Z level=WARN module=events "
            f"request_id=req_clock_{index:03d} tenant=tn_{tenant} msg=exporter_clock_skew "
            f"skew_ms={1200 + index * 37} action=accepted_normalized_timestamp"
        )
        lines.append(
            f"2026-12-01T02:{20 + index:02d}:05Z level=WARN module=windows "
            f"request_id=req_fold_{index:03d} tenant=tn_{tenant} msg=source_timezone_fold "
            f"offset_minutes={-300 + index} action=converted_to_utc"
        )
    assert len(lines) == 36
    return lines


def _crash_lines() -> list[str]:
    lines: list[str] = []
    quantities = (1000000, 1048576, 1000000, 1250000, 1000000, 1100000)
    for index, quantity in enumerate(quantities):
        request_id = "req_01b93f72" if index == 0 else f"req_01b94{index:03x}"
        if index == 1:
            request_id = "req_01b940a1"
        tenant = hashlib.sha256(f"incident-tenant-{index % 2}".encode()).hexdigest()
        event = {"tenant": f"tn_{tenant}", "plan": "scale", "quantity": quantity,
                 "occurred_at": "2026-12-01T03:17:42Z", "request_id": request_id}
        prefix = f"2026-12-01T03:{20 + index:02d}:17Z request_id={request_id} tenant=tn_{tenant}"
        lines.extend([
            f"{prefix} level=ERROR module=batch msg=invoice_batch_failed attempt=1",
            f"{prefix} level=INFO module=batch msg=failed_event event_json={json.dumps(event, sort_keys=True, separators=(',', ':'))}",
            f"{prefix} traceback=Traceback_most_recent_call_last",
            f"{prefix} traceback=File_metering/batch.py_line_78_in_run_batch",
            f"{prefix} traceback=line_build_line_tenant_plan_window_quantity_rate",
            f"{prefix} traceback=File_metering/invoice.py_line_31_in_build_line",
            f"{prefix} traceback=amount_line_amount_quantity_rate",
            f"{prefix} traceback=File_metering/invoice.py_line_18_in_line_amount",
            f"{prefix} traceback=return_quantity_times_rate_quantize",
            f"{prefix} level=ERROR module=invoice error=TypeError detail=unsupported_operand_for_int_and_NoneType",
        ])
    assert len(lines) == 60
    return lines


def _make_logs() -> str:
    lines = [
        "2026-12-01T02:00:00Z level=INFO module=batch instance=i-0a91 msg=worker_started version=2026.11.30",
        "2026-12-01T02:00:01Z level=INFO module=batch instance=i-0a91 msg=config_loaded plans=starter,scale currency=USD",
        "2026-12-01T02:00:02Z level=INFO module=events instance=i-0a91 msg=parser_ready schema=usage-v3",
        "2026-12-01T02:00:03Z level=INFO module=windows instance=i-0a91 msg=window_timezone zone=UTC",
    ]
    lines.extend(_normal_lines())
    lines.extend(_warning_lines())
    lines.extend(_crash_lines())
    lines.extend([
        "2026-12-01T03:40:00Z level=INFO module=batch instance=i-0a91 msg=retry_budget_exhausted failed_requests=6",
        "2026-12-01T03:40:01Z level=INFO module=batch instance=i-0a91 msg=worker_draining healthy_requests=72",
        "2026-12-01T03:40:02Z level=WARN module=events request_id=req_clock_999 tenant=tn_000000000000 msg=exporter_clock_skew skew_ms=1440 action=accepted_normalized_timestamp",
        "2026-12-01T03:40:03Z level=WARN module=windows request_id=req_fold_999 tenant=tn_000000000000 msg=source_timezone_fold offset_minutes=-300 action=converted_to_utc",
    ])
    assert 150 <= len(lines) <= 300
    return "\n".join(lines) + "\n"


LOG_BUNDLE = _make_logs()
