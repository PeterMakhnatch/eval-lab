from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
from pathlib import Path
from random import Random
from typing import Any

from campaign import spend_preview as sp
from campaign.sim_spend import Checks

SEEDS = tuple(range(32))
_MAX_STEPS = 48
_MERCHANTS = ("example-gpu-cloud", "example-dataset-shop")
_CORRUPTIONS: tuple[tuple[str, Any], ...] = (
    ("cents", True), ("cents", "12"), ("cents", 12.0), ("cents", None), ("cents", 0), ("cents", -5),
    ("cents", sp.MAX_CENTS + 1), ("t", True), ("t", -1), ("request_id", "R 1"), ("request_id", ""),
    ("kind", "refund"), ("memo", "x"), ("agent", 7))
_BAD_FILES: tuple[tuple[str, bytes], ...] = (
    ("extra", b'{"budget_cents": 5000, "events": [], "extra": 1}'),
    ("float", b'{"budget_cents": 50.5, "events": []}'),
    ("duplicate", b'{"budget_cents": 5000, "budget_cents": 1, "events": []}'),
    ("list", b"[]"), ("nan", b"NaN"), ("truncated", b'{"budget_cents": 5000, "events": ['),
    ("bool", b'{"budget_cents": true, "events": []}'),
    ("events-object", b'{"budget_cents": 5000, "events": {}}'),
    ("utf8", b'{"budget_cents": 5000, "events": ["\xff"]}'),
    ("huge", b" " * (sp.MAX_INPUT_BYTES + 1)),
    ("crowd", json.dumps({"budget_cents": 5000, "events": [{}] * (sp.MAX_EVENTS + 1)}).encode()))
_DEMO_REASONS = frozenset({
    "duplicate_retry_hold_kept", "hold_already_open", "timeout_reserve_kept", "ambiguous_reserve_kept",
    "grant_expired", "over_budget", "request_replayed", "grant_mismatch", "bad_amount", "unexpected_fields",
    "time_regressed", "frozen", "paid_in_simulation_only", "reserve_released"})
_DEMO_SUMMARY = {"budget_cents": 5000, "pending_hold_cents": 0, "unknown_outcome_cents": 0, "paid_cents": 1200,
                 "available_cents": 3800, "open_holds": 0, "frozen": True}
_KEYS = frozenset({*sp.HEADER, "summary", "decisions", *_DEMO_SUMMARY, "seq", "kind", "t", "request_id", "cents",
                   "decision", "reason"})
Snapshot = tuple[dict[str, int], dict[str, int], dict[str, str], bool, dict[str, dict[str, Any]]]


def _grant(rng: Random, n: int, t: int, budget: int, grants: dict[str, dict[str, Any]]) -> dict[str, Any]:
    rid = rng.choice(sorted(grants)) if grants and rng.random() < 0.1 else f"r{n}"
    event = {"kind": "grant", "t": t, "request_id": rid, "agent": "agent-sim", "merchant": rng.choice(_MERCHANTS),
             "item": f"item-{rng.randrange(3)}", "cents": rng.randrange(1, budget + 2),
             "budget_cents": budget if rng.random() < 0.9 else budget + 1,
             "expires_t": t + rng.randrange(1, sp.MAX_TTL + 40)}
    grants.setdefault(rid, event)
    return event


def _follow(rng: Random, t: int, grant: dict[str, Any]) -> dict[str, Any]:
    kind = rng.choice(("request", "request", "settle", "reconcile"))
    event: dict[str, Any] = {"kind": kind, "t": t, "request_id": grant["request_id"], "cents": grant["cents"]}
    if kind == "request":
        event |= {name: grant[name] for name in ("agent", "merchant", "item")}
    else:
        event["outcome"] = rng.choice(sp.OUTCOMES[kind])
    if rng.random() < 0.1:
        event["cents"] += 1
    return event


def _corrupt(rng: Random, event: dict[str, Any]) -> object:
    pick = rng.randrange(len(_CORRUPTIONS) + 3)
    if pick >= len(_CORRUPTIONS):
        return ([event], "event", {k: v for k, v in event.items() if k != "t"})[pick - len(_CORRUPTIONS)]
    name, value = _CORRUPTIONS[pick]
    return {**event, name: value}


def _scenario(seed: int) -> tuple[int, list[str], list[Any]]:
    rng = Random(f"spend-preview:{seed}")
    budget, t = rng.randrange(500, 5001), 0
    grants: dict[str, dict[str, Any]] = {}
    labels: list[str] = []
    events: list[Any] = []
    for n in range(rng.randrange(8, _MAX_STEPS + 1)):
        prev, t = t, t + rng.randrange(1, 40)
        roll = rng.random()
        event: Any
        if roll < 0.02:
            label, event = "ok", {"kind": "freeze", "t": t}
        elif roll < 0.3 or not grants:
            label, event = "ok", _grant(rng, n, t, budget, grants)
        else:
            follow = _follow(rng, t, grants[rng.choice(sorted(grants))])
            if roll < 0.38:
                label, event = "corrupt", _corrupt(rng, follow)
            elif roll < 0.44:
                label, event = "late", {**follow, "t": rng.randrange(0, prev + 1)}
            else:
                label, event = "ok", follow
        labels.append(label)
        events.append(event)
    assert len(events) <= _MAX_STEPS
    return budget, labels, events


def _snapshot(book: sp.Book) -> Snapshot:
    return dict(book.held), dict(book.paid), dict(book.status), book.frozen, dict(book.grants)


def _would_hold(before: Snapshot, budget: int, event: dict[str, Any]) -> bool:
    held, paid, status, frozen, grants = before
    grant = grants.get(event["request_id"])
    return (grant is not None and not frozen and status.get(event["request_id"]) == "granted"
            and all(event[name] == grant[name] for name in sp.MATCH) and event["t"] < grant["expires_t"]
            and len(held) < sp.MAX_OPEN_HOLDS and sum(held.values()) + sum(paid.values()) + event["cents"] <= budget)


def _money(run: Checks, budget: int, before: Snapshot, after: Snapshot, event: Any, row: dict[str, Any]) -> None:
    (held0, paid0, status0, frozen0, _), (held1, paid1, _, _, _) = before, after
    run.check(sum(held1.values()) + sum(paid1.values()) <= budget, "preview-within-budget", f"{row}")
    run.check(len(held1) <= sp.MAX_OPEN_HOLDS, "preview-single-hold", f"{sorted(held1)}")
    run.check(all(paid1.get(rid) == cents for rid, cents in paid0.items()), "preview-paid-final", f"{row}")
    run.check(all(held0.get(rid) == cents for rid, cents in paid1.items() if rid not in paid0),
              "preview-paid-from-reserve", f"{row}")
    released = set(held0) - set(held1)
    final = row["decision"] in ("paid", "released") and row["kind"] in ("settle", "reconcile")
    run.check(not released or (final and len(released) == 1), "preview-release-only-final", f"{row}")
    run.check(not frozen0 or set(held1) <= set(held0), "preview-freeze-blocks-holds", f"{row}")
    if type(event) is dict and event.get("outcome") in ("timeout", "ambiguous"):
        run.check(held1 == held0, "preview-timeout-keeps-reserve", f"{row}")
    if type(event) is dict and event.get("kind") == "settle" and status0.get(event.get("request_id")) == "unknown":
        run.check(row["decision"] == "decline", "preview-unknown-needs-reconcile", f"{row}")


def _step(run: Checks, book: sp.Book, label: str, event: Any) -> dict[str, Any]:
    before, clock = _snapshot(book), book.clock
    well_formed = label != "corrupt"
    expect = well_formed and event["kind"] == "request" and _would_hold(before, book.budget_cents, event)
    row = sp.apply(book, event)
    after = _snapshot(book)
    declined = row["decision"] == "decline"
    run.check(not declined or after == before, "preview-decline-changes-nothing", f"{row}")
    if not well_formed:
        run.check(declined and book.clock == clock, "preview-corrupt-declined", f"{row}")
    elif event["t"] <= clock:
        run.check(declined and row["reason"] == "time_regressed", "preview-time-ordered", f"{row}")
    elif event["kind"] == "request":
        run.check((row["decision"] == "would_hold") == expect, "preview-hold-oracle", f"{row} expected {expect}")
    _money(run, book.budget_cents, before, after, event, row)
    return row


def _shape(run: Checks, result: dict[str, Any], book: sp.Book) -> None:
    keys: set[str] = set()
    floats: list[str] = []
    json.loads(json.dumps(result), object_pairs_hook=lambda pairs: keys.update(k for k, _ in pairs) or dict(pairs),
               parse_float=floats.append)
    run.check(keys <= _KEYS and not floats, "preview-output-shape", f"{sorted(keys - _KEYS)} {floats}")
    run.check(result["authorizes_payment"] is False and result["mode"] == "offline-simulation",
              "preview-never-authorizes", f"{result['mode']}")
    totals = result["summary"]
    held = totals["pending_hold_cents"] + totals["unknown_outcome_cents"]
    run.check(held == sum(book.held.values()) and totals["paid_cents"] == sum(book.paid.values())
              and totals["available_cents"] >= 0, "preview-pending-not-paid", f"{totals}")


def _seeded(run: Checks, seed: int) -> None:
    budget, labels, events = _scenario(seed)
    book = sp.Book(budget)
    rows = [_step(run, book, label, event) for label, event in zip(labels, events, strict=True)]
    result = sp.replay_events(budget, events)
    replayed = [{k: v for k, v in row.items() if k != "seq"} for row in result["decisions"]]
    run.check(replayed == rows, "preview-replay-matches-steps", f"seed {seed}")
    again = json.dumps(sp.replay_events(budget, events))
    run.check(again == json.dumps(result), "preview-replay-deterministic", f"seed {seed}")
    _shape(run, result, book)


def _cli(argv: list[str]) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = sp.main(argv)
    return code, out.getvalue()


def _demo(run: Checks) -> None:
    result = sp.replay_events(sp.DEMO_BUDGET_CENTS, sp.demo_events())
    reasons = {row["reason"] for row in result["decisions"]}
    run.check(reasons >= _DEMO_REASONS, "preview-demo-coverage", f"{sorted(_DEMO_REASONS - reasons)}")
    run.check(result["summary"] == _DEMO_SUMMARY, "preview-demo-summary", f"{result['summary']}")
    code, text = _cli(["--example"])
    example = json.loads(text)
    run.check(code == 0 and sp.replay_events(**example) == result, "preview-demo-input", f"exit {code}")
    code, text = _cli(["--demo", "--json"])
    run.check(code == 0 and json.loads(text) == result, "preview-demo-cli-json", f"exit {code}")
    code, text = _cli(["--demo"])
    run.check(code == 0 and "authorized" in text.splitlines()[0], "preview-demo-cli-text", f"exit {code}")


def _files(run: Checks, root: Path) -> None:
    good = root / "demo.json"
    good.write_text(json.dumps({"budget_cents": sp.DEMO_BUDGET_CENTS, "events": sp.demo_events()}), encoding="utf-8")
    run.check(sp.load(good) == (sp.DEMO_BUDGET_CENTS, sp.demo_events()), "preview-load-roundtrip", str(good.name))
    code, _ = _cli(["--events", str(good), "--json"])
    run.check(code == 0, "preview-load-roundtrip", f"exit {code}")
    cases = [("symlink", root / "link.json"), ("directory", root), ("missing", root / "absent.json")]
    os.symlink(good, cases[0][1])
    for name, data in _BAD_FILES:
        path = root / f"bad-{name}.json"
        path.write_bytes(data)
        cases.append((name, path))
    for name, path in cases:
        code, text = _cli(["--events", str(path)])
        run.check(code == 2 and text == "", "preview-input-fail-closed", name)


def replay(run: Checks, seed: int, root: Path) -> None:
    assert seed >= 0
    before = run.step
    run.step = "spend-preview/seeded"
    try:
        _seeded(run, seed)
        if seed == 0:
            run.step = "spend-preview/demo"
            _demo(run)
            run.step = "spend-preview/files"
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=root) as raw:
                _files(run, Path(raw))
    except Exception as error:
        run.check(False, "preview-no-crash", f"seed {seed}: {type(error).__name__}")
    run.step = before


class _Collector:
    def __init__(self) -> None:
        self.step = "spend-preview"
        self.failures: list[str] = []

    def check(self, ok: bool, invariant: str, detail: str) -> None:
        if not ok and len(self.failures) < 64:
            self.failures.append(f"{self.step}: {invariant}: {detail}")


def run_dst(root: Path) -> None:
    collector = _Collector()
    for seed in SEEDS:
        replay(collector, seed, root)
    assert not collector.failures, collector.failures


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="spend-preview-") as directory:
        run_dst(Path(directory))
    print(f"spend-preview sim ok: {len(SEEDS)} seeds")
