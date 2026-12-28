from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
from typing import Any

from tidegauge import render
from tidegauge._attrition_input import read

HELP = "count missing evaluations against a planned set of cases and conditions"
DESCRIPTION = """Read a plan and its attempt history as two JSON Lines files.
Each plan row has case and order (an array of condition names).
Each receipt has case, arm, attempt and status. Number attempts from 1 within a case and arm.
Retry only after timeout, incomplete or transport_error. Other statuses are started, invalid,
answered, unmeasured, pass and fail. Reserve attempt 0 for explicit not_started or held.
Only pass and fail are measured. A missing receipt never implies an unstarted or failed trial.
With --strict, any unmeasured slot exits 2. Invalid ledgers exit 3."""
LIMIT = ("The plan defines the denominator. Missing evidence and ungraded replies remain unknown. "
         "Order is the planned order, not proof of dispatch. The reader cannot detect omitted plans.")
Row = dict[str, Any]
Plans = dict[str, tuple[str, ...]]
Receipts = dict[tuple[str, str], tuple[str, ...]]
MEASURED = {"pass": 1, "fail": 0}
NO_START = frozenset(("not_started", "held"))
NO_REPLY = frozenset(("timeout", "incomplete", "transport_error", "started"))


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("plans", nargs="?", type=Path, help="frozen plan with one row per case")
    parser.add_argument("attempts", nargs="?", type=Path, help="one status per numbered attempt")
    parser.add_argument("--demo", action="store_true", help="try five scripted cases with missing evidence")
    parser.add_argument("--pair", nargs=2, metavar=("BASE", "CANDIDATE"), help="bound candidate minus baseline")
    parser.add_argument("--json", action="store_true", help="include final states, position and retry counts by arm")
    parser.add_argument("--strict", action="store_true", help="exit 2 if any planned result is unmeasured")


def _example() -> tuple[Plans, Receipts]:
    order = ("without_note", "with_note")
    plans: Plans = {key: order if i % 2 == 0 else order[::-1] for i, key in enumerate("abcde")}
    receipts = {
        ("a", order[0]): ("fail",), ("a", order[1]): ("pass",),
        ("b", order[0]): ("pass",),
        ("c", order[0]): ("timeout", "timeout"), ("c", order[1]): ("answered",),
        ("d", order[0]): ("not_started",), ("d", order[1]): ("held",),
        ("e", order[0]): ("incomplete", "pass"), ("e", order[1]): ("pass",),
    }
    return plans, receipts


def _arm(plans: Plans, ledger: Receipts, name: str) -> Row:
    final: Counter[str] = Counter()
    first: Counter[str] = Counter()
    initial: Counter[str] = Counter()
    attempts = started = recovered = 0
    for key, order in plans.items():
        history = ledger.get((key, name), ())
        status = history[-1] if history else "missing"
        final[status] += 1
        if order[0] == name:
            first[status] += 1
        if history and status not in NO_START:
            started += 1
            attempts += len(history)
            initial[history[0]] += 1
            recovered += int(len(history) > 1 and status in MEASURED)
    measured = final["pass"] + final["fail"]
    assert sum(final.values()) == len(plans)
    assert started + final["missing"] + sum(final[k] for k in NO_START) == len(plans)
    assert 0 <= recovered <= measured <= started <= attempts
    assert recovered <= attempts - started
    return dict(planned=len(plans), started=started, attempts=attempts, retries=attempts - started,
                recovered=recovered, statuses=dict(sorted(final.items())), measured=measured,
                first_attempt=dict(sorted(initial.items())), scheduled_first=dict(sorted(first.items())),
                without_reply=sum(final[k] for k in NO_REPLY), unmeasured=len(plans) - measured)


def _pair(plans: Plans, ledger: Receipts, base: str, candidate: str) -> Row:
    labels = next(iter(plans.values()))
    if base == candidate or not {base, candidate} <= set(labels):
        raise ValueError("choose two different conditions from the plan")
    wins = losses = ties = lower = upper = 0
    unknown: Counter[str] = Counter()
    for key in plans:
        a = MEASURED.get(ledger.get((key, base), ("missing",))[-1])
        b = MEASURED.get(ledger.get((key, candidate), ("missing",))[-1])
        lower += (0 if b is None else b) - (1 if a is None else a)
        upper += (1 if b is None else b) - (0 if a is None else a)
        if a is None or b is None:
            unknown["neither" if a is None and b is None else "candidate_only" if a is None else "baseline_only"] += 1
            continue
        wins += int(b > a)
        losses += int(b < a)
        ties += int(b == a)
    measured = wins + losses + ties
    assert -len(plans) <= lower <= upper <= len(plans)
    assert measured + unknown.total() == len(plans)
    return dict(baseline=base, candidate=candidate, measured=measured, wins=wins, losses=losses, ties=ties,
                baseline_only=unknown["baseline_only"], candidate_only=unknown["candidate_only"], neither=unknown["neither"],
                observed_delta=(wins - losses) / measured if measured else None,
                net_bounds=[lower, upper], delta_bounds=[lower / len(plans), upper / len(plans)])


def _report(plans: Plans, ledger: Receipts, pair: list[str] | None, demo: bool) -> Row:
    assert plans
    names = sorted(next(iter(plans.values())))
    arms = {name: _arm(plans, ledger, name) for name in names}
    slots = len(plans) * len(names)
    measured = sum(r["measured"] for r in arms.values())
    complete = sum(all(ledger.get((case, arm), ("missing",))[-1] in MEASURED for arm in order)
                   for case, order in plans.items())
    assert complete * len(names) <= measured <= slots
    assert sum(sum(r["scheduled_first"].values()) for r in arms.values()) == len(plans)
    return dict(schema="tidegauge.attrition.v1", plans=len(plans), slots=slots, measured=measured,
                complete=complete, arms=arms, demo=demo, limit=LIMIT,
                pair=_pair(plans, ledger, pair[0], pair[1]) if pair else None)


def _text(report: Row) -> str:
    total = report["plans"]
    lines = [f"{report['complete']} of {total} cases have all results. "
             f"{report['measured']} of {report['slots']} planned slots have grades."]
    if report["demo"]:
        lines.insert(0, "Scripted example with five planned cases")
    header = ["Arm", "Pass", "Fail", "No reply", "Ungraded", "No start", "Missing", "Retries", "Recovered"]
    rows = []
    for name, item in report["arms"].items():
        status = Counter(item["statuses"])
        ungraded = status["invalid"] + status["answered"] + status["unmeasured"]
        row = [status["pass"], status["fail"], item["without_reply"], ungraded,
               status["not_started"] + status["held"], status["missing"]]
        assert sum(row) == total
        rows.append([name, *row, item["retries"], item["recovered"]])
    lines += ["", render.table(header, rows, right=tuple(range(1, len(header)))),
              "", "No reply counts slots with a start but no recorded answer. No start requires an explicit record.",
              "Recovered means a retry produced a grade. Retries do not add planned slots."]
    if pair := report["pair"]:
        delta = pair["observed_delta"]
        value = "unavailable" if delta is None else f"{100 * delta:+.1f} percentage points"
        lo, hi = pair["delta_bounds"]
        lines += ["", f"{pair['candidate']} minus {pair['baseline']}",
                  f"Matched {pair['measured']} of {total}   wins {pair['wins']}   losses {pair['losses']}   ties {pair['ties']}",
                  f"Observed difference on matched pairs   {value}",
                  f"Possible range across all plans   {100 * lo:+.1f} to {100 * hi:+.1f} percentage points",
                  "The range allows each unknown result to pass or fail. It is not a confidence interval."]
    return "\n".join([*lines, "", LIMIT])


def run(args: argparse.Namespace) -> int:
    if args.demo:
        if args.plans is not None or args.attempts is not None:
            raise ValueError("use --demo without input files")
        plans, ledger = _example()
    else:
        if args.plans is None or args.attempts is None:
            raise ValueError("supply both the plan and attempt history or use --demo")
        plans, ledger = read(args.plans, args.attempts)
    pair = args.pair or (["without_note", "with_note"] if args.demo else None)
    report = _report(plans, ledger, pair, args.demo)
    print(render.to_json(report) if args.json else _text(report))
    return 2 if args.strict and report["measured"] != report["slots"] else 0
