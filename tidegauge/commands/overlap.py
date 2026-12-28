from __future__ import annotations

import argparse
from typing import Any

from tidegauge import render

HELP = "bound gains and regressions when only paired pass totals survive"
DESCRIPTION = """How many cases could have changed verdict?
Use two binary scores for each of the same N cases. Remove a case from all three
counts if either verdict is missing. Give totals in baseline, candidate order.
With --max-regressions, exit 0 if the limit always holds, 1 if it always fails,
or 2 if the overlap could change the answer. Impossible counts exit 3."""
LIMIT = "These are exact possibilities for the supplied counts. The reader cannot check which cases were paired."
MAX_PAIRS = 1_000_000_000
Row = dict[str, Any]


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("pairs", type=int, metavar="N", help="cases with two measured outcomes")
    parser.add_argument("first", type=int, metavar="A", help="passes on those cases in the first run")
    parser.add_argument("second", type=int, metavar="B", help="passes on those cases in the second run")
    parser.add_argument("--both", type=int, help="known number passing in both runs")
    parser.add_argument("--max-regressions", type=int, help="limit on first-run passes that became failures")
    parser.add_argument("--json", action="store_true")


def _table(n: int, a: int, b: int, both: int) -> dict[str, int]:
    losses, gains = a - both, b - both
    neither = n - both - losses - gains
    assert min(gains, losses, neither, both) >= 0 and gains - losses == b - a
    return dict(both=both, regressions=losses, gains=gains, neither=neither, changes=gains + losses)


def analyze(n: int, a: int, b: int, *, both: int | None = None, limit: int | None = None) -> Row:
    if not all(type(x) is int for x in (n, a, b)) or not 1 <= n <= MAX_PAIRS:
        raise ValueError(f"expected 1 to {MAX_PAIRS} measured pairs and integer pass counts")
    if not (0 <= a <= n and 0 <= b <= n):
        raise ValueError("each pass total must be between 0 and the number of pairs")
    low, high = max(0, a + b - n), min(a, b)
    if both is not None and (type(both) is not int or not low <= both <= high):
        raise ValueError(f"impossible overlap, expected {low} to {high} passing in both runs")
    if limit is not None and (type(limit) is not int or not 0 <= limit <= MAX_PAIRS):
        raise ValueError(f"expected a regression limit from 0 to {MAX_PAIRS}")
    few, many = _table(n, a, b, high), _table(n, a, b, low)
    assert few["changes"] == abs(a - b) <= many["changes"] <= n
    assert many["changes"] - few["changes"] == 2 * (high - low)
    known = _table(n, a, b, both) if both is not None else None
    decision = None
    if limit is not None:
        best, worst = (known or few)["regressions"], (known or many)["regressions"]
        decision = "within_limit" if worst <= limit else "over_limit" if best > limit else "unresolved"
    return dict(schema="tidegauge.overlap.v1", pairs=n, first=a, second=b, net=b - a,
                totals_only=dict(fewest=few, most=many, possible_tables=high - low + 1),
                observed=known, max_regressions=limit, decision=decision, note=LIMIT)


def paired_summary(pair: Row) -> str:
    n = pair["paired"]
    if not pair["matched"]:
        return "No shared cases. Changes are unknown."
    low, high = pair["all_shared_net_bounds"]
    missing = ""
    if pair["excluded"]:
        missing = (f" Across all {pair['matched']} shared cases, the net change could range from "
                   f"{low:+d} to {high:+d} passes if each missing or unusable verdict can pass or fail.")
    if n == 0:
        return "No cases had two measured verdicts. Changes are unknown." + missing
    common = pair["pass_to_pass"]
    a, b = common + pair["pass_to_fail"], common + pair["fail_to_pass"]
    result = analyze(n, a, b, both=common)
    actual = result["observed"]
    assert actual["neither"] == pair["fail_to_fail"]
    return (f"Passes on {render.count(n, 'measured pair')} went from {a} to {b} (net {b - a:+d}). "
            f"Changes in the records · {actual['changes']} total · {render.count(actual['gains'], 'gain')} · "
            f"{render.count(actual['regressions'], 'regression')}. " + _bounds(result) + missing)


def _bounds(result: Row) -> str:
    totals = result["totals_only"]
    few, many = totals["fewest"]["changes"], totals["most"]["changes"]
    if few == many:
        return f"The pass totals alone fix the number of changes at {few}."
    return f"The pass totals alone allow {few} to {many} changes in steps of 2."


def text(result: Row) -> str:
    values = result["totals_only"]
    lines = [f"{result['pairs']} measured pairs   Passes {result['first']} to {result['second']}   Net {result['net']:+d}",
             _bounds(result)]
    tables = [("Fewest changes", values["fewest"]), ("Most changes", values["most"])]
    if values["possible_tables"] == 1:
        tables = [("Only possibility", values["fewest"])]
    if result["observed"] is not None:
        tables.append(("Supplied overlap", result["observed"]))
    rows = [[name, row["both"], row["regressions"], row["gains"], row["neither"], row["changes"]] for name, row in tables]
    lines.append(render.table(["Evidence", "Both pass", "Regressions", "Gains", "Both fail", "Changes"],
                              rows, right=(1, 2, 3, 4, 5)))
    if result["decision"] is not None:
        lines.append(f"Regression limit {result['max_regressions']}   {result['decision'].replace('_', ' ')}")
        if result["decision"] == "unresolved":
            lines.append("Supply --both from paired records to settle the decision.")
    return "\n".join([*lines, LIMIT])


def run(args: argparse.Namespace) -> int:
    data = analyze(args.pairs, args.first, args.second, both=args.both, limit=args.max_regressions)
    print(render.to_json(data) if args.json else text(data))
    return {None: 0, "within_limit": 0, "over_limit": 1, "unresolved": 2}[data["decision"]]
