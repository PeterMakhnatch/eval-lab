from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_EVENTS = 256
MAX_INPUT_BYTES = 65_536
MAX_CENTS = 1_000_000
MAX_T = 10**9
MAX_TTL = 300
MAX_OPEN_HOLDS = 1
DEMO_BUDGET_CENTS = 5000
HEADER = {"mode": "offline-simulation", "authorizes_payment": False, "unit": "usd_cents"}
OUTCOMES = {"settle": ("paid", "failed", "timeout", "ambiguous"), "reconcile": ("paid", "not_paid")}
MATCH = ("agent", "merchant", "item", "cents")
_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,47}")
_IDS = ("request_id", "agent", "merchant", "item")
_FIELDS = {
    "grant": frozenset({"kind", "t", "request_id", *MATCH, "budget_cents", "expires_t"}),
    "request": frozenset({"kind", "t", "request_id", *MATCH}),
    "settle": frozenset({"kind", "t", "request_id", "outcome", "cents"}),
    "reconcile": frozenset({"kind", "t", "request_id", "outcome", "cents"}),
    "freeze": frozenset({"kind", "t"}),
}


class PreviewError(ValueError):
    pass


def _count(value: object) -> bool:
    return type(value) is int and 1 <= value <= MAX_CENTS


@dataclass
class Book:
    budget_cents: int
    clock: int = -1
    frozen: bool = False
    grants: dict[str, dict[str, Any]] = field(default_factory=dict)
    status: dict[str, str] = field(default_factory=dict)
    held: dict[str, int] = field(default_factory=dict)
    paid: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _count(self.budget_cents):
            raise PreviewError(f"budget_cents must be an int from 1 to {MAX_CENTS}")


def _committed(book: Book) -> int:
    return sum(book.held.values()) + sum(book.paid.values())


def _check_book(book: Book) -> None:
    assert all(_count(cents) for cents in (*book.held.values(), *book.paid.values()))
    assert len(book.held) <= MAX_OPEN_HOLDS
    assert _committed(book) <= book.budget_cents
    assert all(book.status[rid] in ("held", "unknown") for rid in book.held)
    assert all(book.status[rid] == "paid" for rid in book.paid)
    assert not set(book.held) & set(book.paid)


def _shape(raw: object) -> str | None:
    if not isinstance(raw, dict):
        return "not_an_object"
    event: dict[str, Any] = raw
    kind = event.get("kind")
    if type(kind) is not str or kind not in _FIELDS:
        return "unknown_kind"
    if set(event) != _FIELDS[kind]:
        return "unexpected_fields"
    for name in ("t", "expires_t"):
        if name in event and (type(event[name]) is not int or not 0 <= event[name] <= MAX_T):
            return "bad_time"
    for name in _IDS:
        if name in event and (type(event[name]) is not str or _ID.fullmatch(event[name]) is None):
            return "bad_identifier"
    for name in ("cents", "budget_cents"):
        if name in event and not _count(event[name]):
            return "bad_amount"
    if "outcome" in event and (type(event["outcome"]) is not str or event["outcome"] not in OUTCOMES[kind]):
        return "bad_outcome"
    return None


def _row(event: object, decision: str, reason: str) -> dict[str, Any]:
    data: dict[Any, Any] = event if type(event) is dict else {}
    kind, rid, t, cents = (data.get(name) for name in ("kind", "request_id", "t", "cents"))
    return {
        "kind": kind if type(kind) is str and kind in _FIELDS else "unknown",
        "t": t if type(t) is int and 0 <= t <= MAX_T else None,
        "request_id": rid if type(rid) is str and _ID.fullmatch(rid) else None,
        "cents": cents if _count(cents) else None,
        "decision": decision,
        "reason": reason,
    }


def _grant(book: Book, event: dict[str, Any]) -> dict[str, Any]:
    if event["request_id"] in book.grants:
        return _row(event, "decline", "grant_replayed")
    if not event["t"] < event["expires_t"] <= event["t"] + MAX_TTL:
        return _row(event, "decline", "bad_expiry")
    if event["budget_cents"] != book.budget_cents:
        return _row(event, "decline", "budget_mismatch")
    if event["cents"] > event["budget_cents"]:
        return _row(event, "decline", "over_limit")
    book.grants[event["request_id"]] = dict(event)
    book.status[event["request_id"]] = "granted"
    return _row(event, "recorded", "simulated_grant_noted_not_authorization")


def _request(book: Book, event: dict[str, Any]) -> dict[str, Any]:
    rid = event["request_id"]
    grant, state = book.grants.get(rid), book.status.get(rid)
    if book.frozen:
        return _row(event, "decline", "frozen")
    if grant is None:
        return _row(event, "decline", "no_matching_grant")
    if state in ("held", "unknown"):
        return _row(event, "decline", "duplicate_retry_hold_kept")
    if state != "granted":
        return _row(event, "decline", "request_replayed")
    if any(event[name] != grant[name] for name in MATCH):
        return _row(event, "decline", "grant_mismatch")
    if event["t"] >= grant["expires_t"]:
        return _row(event, "decline", "grant_expired")
    if len(book.held) >= MAX_OPEN_HOLDS:
        return _row(event, "decline", "hold_already_open")
    if _committed(book) + event["cents"] > book.budget_cents:
        return _row(event, "decline", "over_budget")
    book.held[rid] = event["cents"]
    book.status[rid] = "held"
    return _row(event, "would_hold", "reserve_pending_not_paid")


def _close(book: Book, event: dict[str, Any], paid: bool) -> dict[str, Any]:
    rid = event["request_id"]
    cents = book.held.pop(rid)
    if paid:
        book.paid[rid] = cents
        book.status[rid] = "paid"
        return _row(event, "paid", "paid_in_simulation_only")
    book.status[rid] = "released"
    return _row(event, "released", "reserve_released")


def _settle(book: Book, event: dict[str, Any]) -> dict[str, Any]:
    rid = event["request_id"]
    state = book.status.get(rid)
    if state == "unknown":
        return _row(event, "decline", "awaiting_reconciliation")
    if state != "held":
        return _row(event, "decline", "no_open_hold")
    if event["cents"] != book.held[rid]:
        book.status[rid] = "unknown"
        return _row(event, "pending_reconcile", "amount_mismatch_reserve_kept")
    if event["outcome"] in ("paid", "failed"):
        return _close(book, event, event["outcome"] == "paid")
    book.status[rid] = "unknown"
    return _row(event, "pending_reconcile", f"{event['outcome']}_reserve_kept")


def _reconcile(book: Book, event: dict[str, Any]) -> dict[str, Any]:
    rid = event["request_id"]
    if book.status.get(rid) != "unknown":
        return _row(event, "decline", "nothing_to_reconcile")
    if event["cents"] != book.held[rid]:
        return _row(event, "decline", "amount_mismatch")
    return _close(book, event, event["outcome"] == "paid")


def _freeze(book: Book, event: dict[str, Any]) -> dict[str, Any]:
    book.frozen = True
    return _row(event, "frozen", "new_holds_blocked_reserves_kept")


_HANDLERS = {"grant": _grant, "request": _request, "settle": _settle, "reconcile": _reconcile, "freeze": _freeze}


def apply(book: Book, event: object) -> dict[str, Any]:
    reason = _shape(event)
    if reason is not None:
        return _row(event, "decline", reason)
    assert isinstance(event, dict)
    if event["t"] <= book.clock:
        return _row(event, "decline", "time_regressed")
    book.clock = event["t"]
    row = _HANDLERS[event["kind"]](book, event)
    _check_book(book)
    return row


def summary(book: Book) -> dict[str, Any]:
    pending = sum(cents for rid, cents in book.held.items() if book.status[rid] == "held")
    unknown = sum(cents for rid, cents in book.held.items() if book.status[rid] == "unknown")
    paid = sum(book.paid.values())
    assert pending + unknown == sum(book.held.values())
    return {"budget_cents": book.budget_cents, "pending_hold_cents": pending, "unknown_outcome_cents": unknown,
            "paid_cents": paid, "available_cents": book.budget_cents - pending - unknown - paid,
            "open_holds": len(book.held), "frozen": book.frozen}


def replay_events(budget_cents: object, events: object) -> dict[str, Any]:
    if not _count(budget_cents):
        raise PreviewError(f"budget_cents must be an int from 1 to {MAX_CENTS}")
    if type(events) is not list or len(events) > MAX_EVENTS:
        raise PreviewError(f"events must be a list of at most {MAX_EVENTS} items")
    assert isinstance(budget_cents, int)
    book = Book(budget_cents)
    decisions = [{"seq": seq, **apply(book, event)} for seq, event in enumerate(events, 1)]
    result = {**HEADER, "summary": summary(book), "decisions": decisions}
    assert result["summary"]["available_cents"] >= 0
    return result


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise PreviewError("input repeats a key")
        out[key] = value
    return out


def _no_float(text: str) -> Any:
    raise PreviewError("input numbers must be integers")


def _strict_json(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_float=_no_float, parse_constant=_no_float)
    except PreviewError:
        raise
    except (ValueError, RecursionError) as error:
        raise PreviewError("input is not strict JSON") from error


def load(path: Path) -> tuple[Any, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise PreviewError("input must be a regular file")
            raw = handle.read(MAX_INPUT_BYTES + 1)
    except OSError as error:
        raise PreviewError("cannot read the input file") from error
    if len(raw) > MAX_INPUT_BYTES:
        raise PreviewError(f"input is larger than {MAX_INPUT_BYTES} bytes")
    try:
        data = _strict_json(raw.decode("utf-8"))
    except UnicodeDecodeError as error:
        raise PreviewError("input is not UTF-8") from error
    if type(data) is not dict or set(data) != {"budget_cents", "events"}:
        raise PreviewError("input must be an object with exactly budget_cents and events")
    return data["budget_cents"], data["events"]


def _ask(t: int, rid: str, cents: int, item: str = "eval-batch-small") -> dict[str, Any]:
    return {"kind": "request", "t": t, "request_id": rid, "agent": "agent-demo",
            "merchant": "example-gpu-cloud", "item": item, "cents": cents}


def _allow(t: int, rid: str, cents: int, expires_t: int, item: str = "eval-batch-small") -> dict[str, Any]:
    return {**_ask(t, rid, cents, item), "kind": "grant", "budget_cents": DEMO_BUDGET_CENTS, "expires_t": expires_t}


def _end(kind: str, t: int, rid: str, outcome: str, cents: int) -> dict[str, Any]:
    return {"kind": kind, "t": t, "request_id": rid, "outcome": outcome, "cents": cents}


def demo_events() -> list[dict[str, Any]]:
    retry = "eval-batch-retry"
    return [
        _allow(1, "r-001", 1200, 121), _ask(2, "r-001", 1200), _ask(3, "r-001", 1200),
        _allow(4, "r-002", 800, 40), _ask(5, "r-002", 800), _end("settle", 10, "r-001", "timeout", 1200),
        _ask(11, "r-002", 800), _end("reconcile", 30, "r-001", "paid", 1200), _ask(45, "r-002", 800),
        _allow(50, "r-003", 900, 110, retry), _ask(51, "r-003", 900, retry),
        _end("settle", 52, "r-003", "ambiguous", 900), _end("reconcile", 60, "r-003", "not_paid", 900),
        _allow(61, "r-004", 4000, 120), _ask(62, "r-004", 4000), _ask(63, "r-001", 1200),
        _ask(64, "r-004", 3999), {**_ask(65, "r-004", 4000), "cents": "4000"},
        {**_ask(66, "r-004", 4000), "memo": "x"}, _ask(20, "r-003", 900, retry), {"kind": "freeze", "t": 70},
        _allow(71, "r-005", 300, 100), _ask(72, "r-005", 300),
    ]


def _cell(value: object) -> str:
    return "-" if value is None else str(value)


def render(result: dict[str, Any]) -> str:
    lines = ["Offline simulation. No payment was requested or authorized. All amounts use whole USD cents."]
    for row in result["decisions"]:
        lines.append(f"{row['seq']:>3} t={_cell(row['t']):<4} {row['kind']:<9} {_cell(row['request_id']):<7} "
                     f"{_cell(row['cents']):>5}  {row['decision']:<17} {row['reason']}")
    lines.append("budget {budget_cents}  pending_hold {pending_hold_cents}  unknown_outcome {unknown_outcome_cents}  "
                 "paid {paid_cents}  available {available_cents}  open_holds {open_holds}  frozen {frozen}"
                 .format(**result["summary"]))
    return "\n".join(lines)


def _epilog() -> str:
    kinds = " / ".join(f"{kind} needs {', '.join(sorted(names))}" for kind, names in _FIELDS.items())
    return (f"--events PATH reads one JSON object {{\"budget_cents\": INT, \"events\": [...]}} of at most "
            f"{MAX_INPUT_BYTES} bytes and {MAX_EVENTS} events. {kinds}. "
            "Use integer USD cents. A grant represents a simulated decision. No real payment is authorized.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m campaign.spend_preview", epilog=_epilog(),
                                     description="Offline spend decision replay. It pays and authorizes nothing.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true")
    source.add_argument("--events", type=Path, metavar="PATH", help="replay grants, requests and outcomes from a private JSON file")
    source.add_argument("--example", action="store_true", help="print a valid example input as JSON")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.example:
        print(json.dumps({"budget_cents": DEMO_BUDGET_CENTS, "events": demo_events()}, indent=2))
        return 0
    try:
        budget, events = (DEMO_BUDGET_CENTS, demo_events()) if args.demo else load(args.events)
        result = replay_events(budget, events)
    except PreviewError as error:
        print(f"spend_preview: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2) if args.json else render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
