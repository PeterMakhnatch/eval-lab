from __future__ import annotations

import argparse
import dataclasses
import importlib
import json
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import suite_saga_data as data
from .rt_common import canon

SCHEMA = 1
FORWARD_STEPS = ("reserve", "capture", "confirm")
MAX_STEPS = len(FORWARD_STEPS)
MAX_ATTEMPTS = 3
UNDO = {"reserve": "release", "capture": "refund"}
ACTION_STEP = {"release": "reserve", "refund": "capture"}
ORDER = ("o1", "a", 1, 500)
PACKAGE = "sagagold"
VERDICTS = ("exact", "forward", "prefix", "extra", "mismatch")


@dataclasses.dataclass(frozen=True)
class Failure:
    failed: str
    completed: tuple[str, ...]
    stock: int
    declined: bool
    lose: int
    expire: bool
    status: str
    reason: str
    kind: str

    def __post_init__(self) -> None:
        assert self.failed in FORWARD_STEPS
        assert self.kind in ("step", "full")
        assert 0 <= self.stock <= 5
        assert 0 <= self.lose <= MAX_ATTEMPTS
        assert self.status in ("rejected", "compensated")
        assert len(self.completed) <= MAX_STEPS
        assert len(set(self.completed)) == len(self.completed)
        assert all(step in FORWARD_STEPS and step != "confirm" for step in self.completed)


FAILURES = (
    Failure("reserve", (), 0, False, 0, False, "rejected", "insufficient_stock", "step"),
    Failure("capture", ("reserve",), 5, True, 0, False, "compensated", "payment_declined", "step"),
    Failure("confirm", ("capture",), 5, False, 0, True, "compensated", "hold_expired", "step"),
    Failure("capture", ("reserve", "capture"), 5, False, MAX_ATTEMPTS, False, "compensated", "payment_timeout", "full"),
)
assert tuple(row.failed for row in FAILURES if row.kind == "step") == FORWARD_STEPS
assert sum(row.kind == "full" for row in FAILURES) == 1
assert all(ACTION_STEP[UNDO[step]] == step for step in UNDO)
assert set(UNDO) == set(ACTION_STEP.values()) and "confirm" not in UNDO


def expected_trace(completed: Sequence[str]) -> tuple[str, ...]:
    steps = tuple(completed)
    assert len(steps) <= MAX_STEPS and len(set(steps)) == len(steps)
    assert all(step in UNDO for step in steps)
    return tuple(reversed(steps))


def classify(trace: Sequence[str], completed: Sequence[str]) -> str:
    expected, got = expected_trace(completed), tuple(trace)
    assert len(got) <= MAX_STEPS + 1
    if got == expected:
        return "exact"
    if got == tuple(completed):
        return "forward"
    if got and len(got) < len(expected) and got == expected[: len(got)]:
        return "prefix"
    if len(got) > len(expected) and expected == got[: len(expected)]:
        return "extra"
    return "mismatch"


def trace_exact(trace: Sequence[str], completed: Sequence[str]) -> bool:
    return classify(trace, completed) == "exact"


def _row(failed: str, completed: Sequence[str], trace: Sequence[str]) -> dict[str, Any]:
    done, got = tuple(completed), tuple(trace)
    verdict = classify(got, done)
    assert verdict in VERDICTS
    return {
        "failed": failed,
        "completed": list(done),
        "trace": list(got),
        "expected": list(expected_trace(done)),
        "verdict": verdict,
        "ok": verdict == "exact",
    }


def reference_trace(fail_at: int, forward: bool = False) -> dict[str, Any]:
    assert type(fail_at) is int and 0 <= fail_at < MAX_STEPS
    completed: list[str] = []
    failed = False
    for index, step in enumerate(FORWARD_STEPS):
        if index == fail_at:
            failed = True
            break
        completed.append(step)
    assert failed and FORWARD_STEPS[fail_at] not in completed
    ordered = tuple(completed if forward else reversed(completed))
    assert len(ordered) == len(completed) <= MAX_STEPS
    trace = tuple(ACTION_STEP[UNDO[step]] for step in ordered)
    return _row(FORWARD_STEPS[fail_at], completed, trace)


def reference_report() -> list[dict[str, Any]]:
    rows = [reference_trace(index) for index in range(MAX_STEPS)]
    assert len(rows) == MAX_STEPS
    assert [row["failed"] for row in rows] == list(FORWARD_STEPS)
    return rows


class Clock:
    def __init__(self, expire: bool) -> None:
        self.expire, self.calls, self.now = expire, 0, 100

    def __call__(self) -> int:
        self.calls += 1
        assert self.calls <= 8
        if self.expire and self.calls == 2:
            self.now = 500
        value, self.now = self.now, self.now + 1
        return value


class Transport:
    def __init__(self, inventory: Any, trace: list[str]) -> None:
        self.inventory, self.trace = inventory, trace

    def __call__(self, request: dict[str, Any]) -> Any:
        assert type(request) is dict and request.get("op") in ("reserve", "confirm", "release")
        if request["op"] == "release":
            assert len(self.trace) < MAX_STEPS
            self.trace.append("release")
        return self.inventory.handle(dict(request))


class Gateway:
    def __init__(self, declined_type: Any, trace: list[str], declined: bool, lose: int) -> None:
        assert 0 <= lose <= MAX_ATTEMPTS
        self.declined_type, self.trace = declined_type, trace
        self.declined, self.lose, self.open = declined, lose, {}

    def capture(self, key: str, amount: int) -> str:
        assert type(key) is str and type(amount) is int and amount > 0
        if self.declined:
            raise self.declined_type(key)
        self.open.setdefault(key, "pay-" + key)
        if self.lose:
            self.lose -= 1
            raise TimeoutError("lost reply")
        return self.open[key]

    def refund(self, key: str) -> None:
        assert type(key) is str and len(self.trace) < MAX_STEPS
        self.trace.append("refund")
        self.open.pop(key, None)


def _purge() -> None:
    names = [name for name in sys.modules if name == PACKAGE or name.startswith(PACKAGE + ".")]
    assert len(names) <= 8
    for name in names:
        del sys.modules[name]


def _load(root: Path, logic: str) -> tuple[Any, Any]:
    pkg = root / PACKAGE
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "contract.py").write_text(data.GOLD_CONTRACT)
    (pkg / "inventory.py").write_text(data.GOLD_INVENTORY)
    (pkg / "checkout.py").write_text(data.GOLD_WIRE + logic)
    _purge()
    sys.path.insert(0, str(root))
    try:
        checkout = importlib.import_module(PACKAGE + ".checkout")
        inventory = importlib.import_module(PACKAGE + ".inventory")
    finally:
        sys.path.pop(0)
    assert checkout.MAX_ATTEMPTS == MAX_ATTEMPTS
    return checkout, inventory


def _levels(available: int) -> dict[str, dict[str, int]]:
    assert 0 <= available <= 5
    return {"a": {"available": available, "held": 0, "sold": 0}}


def _run_failure(checkout: Any, inventory: Any, case: Failure) -> dict[str, Any]:
    trace: list[str] = []
    gateway = Gateway(checkout.PaymentDeclined, trace, case.declined, case.lose)
    stock = inventory.Inventory({"a": case.stock})
    clock = Clock(case.expire)
    place = checkout.Checkout(Transport(stock, trace), gateway, clock).place
    error = None
    outcome: dict[str, Any] | None = None
    try:
        outcome = place(*ORDER)
    except Exception as exc:
        error = type(exc).__name__
        assert len(error) <= 64
    mapped = tuple(ACTION_STEP[action] for action in trace)
    row = _row(case.failed, case.completed, mapped)
    levels = stock.levels(clock.now) if error is None else None
    wanted = _levels(case.stock if case.stock == 0 else 5)
    settled = (
        error is None
        and outcome is not None
        and outcome["order_id"] == ORDER[0]
        and outcome["status"] == case.status
        and outcome["reason"] == case.reason
        and outcome["payment_id"] is None
        and (outcome["reservation_token"] is None) == (case.status == "rejected")
        and levels == wanted
        and not gateway.open
    )
    return {
        **row,
        "kind": case.kind,
        "reason": case.reason,
        "status": None if outcome is None else outcome["status"],
        "error": error,
        "ok": row["ok"] and settled,
    }


def _gold_rows(logic: str) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="saga-checks-") as raw:
        checkout, inventory = _load(Path(raw), logic)
        try:
            rows = [_run_failure(checkout, inventory, case) for case in FAILURES]
        finally:
            _purge()
    assert len(rows) == len(FAILURES) <= MAX_STEPS + 1
    return rows


def build_report(logic: str | None = None) -> dict[str, Any]:
    source = data.GOLD_LOGIC if logic is None else logic
    assert type(source) is str and source
    reference = reference_report()
    gold = _gold_rows(source)
    steps = [row for row in gold if row["kind"] == "step"]
    full = [row for row in gold if row["kind"] == "full"]
    assert len(steps) == MAX_STEPS and len(full) == 1
    ok = all(row["ok"] for row in (*reference, *gold))
    return {
        "schema": SCHEMA,
        "ok": ok,
        "reference": reference,
        "steps": steps,
        "full_reverse": full[0],
    }


def _text(report: dict[str, Any]) -> str:
    lines = [f"Saga compensation: {'PASS' if report['ok'] else 'FAIL'}"]
    rows = (*report["reference"], *report["steps"], report["full_reverse"])
    assert len(rows) <= MAX_STEPS * 2 + 1
    for row in rows:
        lines.append(
            f"{row['failed']} completed={row['completed']} trace={row['trace']} "
            f"verdict={row['verdict']}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.suite_saga_checks",
        description=(
            "Fail each saga forward step and require the compensation trace to be "
            "exactly the completed steps in reverse order."
        ),
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a trace is not exact")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report()
        rendered = canon(report) if args.json else _text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _swap_timeout(logic: str) -> str:
    old = "self._refund(capture_key)\n            self._release(text, release_key)"
    new = "self._release(text, release_key)\n            self._refund(capture_key)"
    assert logic.count(old) == 1
    return logic.replace(old, new, 1)


def _drop_release(logic: str) -> str:
    old = "self._refund(capture_key)\n            self._release(text, release_key)\n"
    new = "self._refund(capture_key)\n"
    assert logic.count(old) == 1
    return logic.replace(old, new, 1)


def _extra_release(logic: str) -> str:
    old = 'self._refund(capture_key)\n            return _outcome(order_id, "compensated", "hold_expired", text, None)'
    new = (
        "self._refund(capture_key)\n            self._release(text, release_key)\n"
        '            return _outcome(order_id, "compensated", "hold_expired", text, None)'
    )
    assert logic.count(old) == 1
    return logic.replace(old, new, 1)


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_reference() -> None:
    rows = reference_report()
    assert all(row["ok"] and row["verdict"] == "exact" for row in rows)
    assert rows[0]["trace"] == [] and rows[1]["trace"] == ["reserve"]
    assert rows[2]["completed"] == ["reserve", "capture"]
    assert rows[2]["trace"] == ["capture", "reserve"]
    forward = reference_trace(2, forward=True)
    assert not forward["ok"] and forward["verdict"] == "forward"
    assert reference_trace(0, forward=True)["ok"] and reference_trace(1, forward=True)["ok"]
    assert classify(("capture",), ("reserve", "capture")) == "prefix"
    assert classify(("capture", "reserve", "reserve"), ("reserve", "capture")) == "extra"
    assert classify(("confirm",), ("reserve",)) == "mismatch"


def _dst_gold(report: dict[str, Any]) -> None:
    assert report["ok"] and report["schema"] == SCHEMA
    assert [row["failed"] for row in report["steps"]] == list(FORWARD_STEPS)
    declined, expired = report["steps"][1], report["steps"][2]
    assert declined["trace"] == ["reserve"] and declined["reason"] == "payment_declined"
    assert expired["trace"] == ["capture"] and expired["reason"] == "hold_expired"
    full = report["full_reverse"]
    assert full["reason"] == "payment_timeout" and full["verdict"] == "exact"
    assert full["trace"] == ["capture", "reserve"] == full["expected"]
    assert full["completed"] == ["reserve", "capture"]
    again = build_report()
    assert canon(again) == canon(report)


def _dst_mutants() -> None:
    logic = data.GOLD_LOGIC
    swapped = build_report(_swap_timeout(logic))
    assert not swapped["ok"] and swapped["full_reverse"]["verdict"] == "forward"
    assert swapped["full_reverse"]["trace"] == ["reserve", "capture"]
    assert all(row["ok"] for row in swapped["steps"])
    dropped = build_report(_drop_release(logic))
    assert not dropped["ok"] and dropped["full_reverse"]["verdict"] == "prefix"
    assert dropped["full_reverse"]["trace"] == ["capture"]
    extra = build_report(_extra_release(logic))
    assert not extra["ok"] and extra["steps"][2]["verdict"] == "extra"
    assert extra["steps"][2]["trace"] == ["capture", "reserve"]
    assert extra["full_reverse"]["ok"]


def _dst_cli(root: Path, report: dict[str, Any]) -> None:
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and errors == "" and "--json" in output and "--strict" in output
    code, output, errors = _dst_capture(("--json", "--strict"))
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert json.loads(output)["ok"] is True
    out = root / "nested" / "report.json"
    assert _dst_capture(("--json", "--strict", "--out", str(out))) == (0, "", "")
    assert out.read_text(encoding="utf-8") == canon(report) + "\n"
    code, output, errors = _dst_capture(())
    assert code == 0 and errors == "" and output.startswith("Saga compensation: PASS\n")
    assert "verdict=exact" in output and "trace=['capture', 'reserve']" in output
    code, output, errors = _dst_capture(("--nope",))
    assert code == 2 and output == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_reference()
    report = build_report()
    _dst_gold(report)
    _dst_mutants()
    with tempfile.TemporaryDirectory(prefix="saga-checks-dst-", dir=root) as raw:
        _dst_cli(Path(raw), report)


if __name__ == "__main__":
    raise SystemExit(main())
