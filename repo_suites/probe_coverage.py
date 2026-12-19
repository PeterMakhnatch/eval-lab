from __future__ import annotations

from pathlib import Path
from typing import Any

MODES = ("team-falsify", "falsify-loop")
STATES = ("reported", "timed_out_zero", "other_zero", "unknown")
Row = dict[str, Any]


def _consistent(records: Any, total: int, failed: int) -> bool:
    if not isinstance(records, list) or len(records) != total or total > 10_000:
        return False
    failures = 0
    for row in records:
        if not isinstance(row, dict) or type(row.get("passed")) is not bool:
            return False
        if "rc" in row and (type(row["rc"]) is not int or row["passed"] != (row["rc"] == 0)):
            return False
        failures += not row["passed"]
    return failures == failed


def state(summary: Row, findings: Row) -> str:
    total, failed = findings.get("probes_total"), findings.get("probes_failed")
    if type(total) is not int or type(failed) is not int or not 0 <= failed <= total <= 10_000:
        return "unknown"
    if "probes" in findings and not _consistent(findings["probes"], total, failed):
        return "unknown"
    seats = summary.get("seats", {})
    if not isinstance(seats, dict) or not isinstance(seats.get("falsifier", {}), dict):
        return "unknown"
    seat = seats.get("falsifier", {})
    flags = [obj[key] for obj, key in ((seat, "timed_out"), (findings, "falsifier_timed_out")) if key in obj]
    if any(type(flag) is not bool for flag in flags) or len(set(flags)) > 1:
        return "unknown"
    if any(flags):
        return "unknown" if total else "timed_out_zero"
    return "reported" if total else "other_zero"


def empty() -> dict[str, int]:
    return dict(runs=0, reported=0, timed_out_zero=0, other_zero=0, unknown=0,
                passed_zero=0, passed_timeout=0, passed_unknown=0)


def count(coverage: dict[str, int], row: Row, threshold: float) -> None:
    if row["mode"] not in MODES:
        return
    bucket = row["probe_state"]
    assert bucket in STATES and 0 < threshold <= 1
    coverage["runs"] += 1
    coverage[bucket] += 1
    if row["reward"] is not None and row["reward"] >= threshold:
        coverage["passed_zero"] += bucket in ("timed_out_zero", "other_zero")
        coverage["passed_timeout"] += bucket == "timed_out_zero"
        coverage["passed_unknown"] += bucket == "unknown"
    assert sum(coverage[key] for key in STATES) == coverage["runs"]
    assert coverage["passed_timeout"] <= coverage["timed_out_zero"] <= coverage["runs"]
    assert coverage["passed_timeout"] <= coverage["passed_zero"] <= coverage["timed_out_zero"] + coverage["other_zero"]
    assert coverage["passed_unknown"] <= coverage["unknown"]


def complete(overall: dict[str, Row]) -> bool:
    entries = [overall[mode]["probe_coverage"] for mode in MODES]
    return any(item["runs"] for item in entries) and all(item["runs"] == item["reported"] for item in entries)


def table(overall: dict[str, Row]) -> list[tuple[str, list[int]]]:
    rows = []
    keys = ("runs", *STATES, "passed_zero", "passed_timeout", "passed_unknown")
    for mode in MODES:
        item = overall.get(mode, {}).get("probe_coverage", {})
        if item.get("runs"):
            values = [item.get(key) for key in keys]
            if any(type(value) is not int or not 0 <= value <= 10_000 for value in values):
                raise ValueError("invalid coverage counts")
            rows.append((mode, values))
    return rows


HEAD = ("Mode", "Runs", "With probes", "Timeout with 0", "Other 0", "Unknown", "Pass with 0",
        "Pass with timeout and 0", "Pass with unknown")
NOTE = ("All selected falsifier workflows. Pass uses the task reward threshold of 0.999. "
        "Zero needs an explicit zero count. Unknown includes missing totals and conflicting evidence. "
        "A pass can coexist with zero probes. These counts do not change task scores.")


def markdown(overall: dict[str, Row]) -> list[str]:
    rows = table(overall)
    if not rows:
        return []
    headers = ["", "## Falsifier coverage", "", NOTE, "", "| " + " | ".join(HEAD) + " |", "|" + "---|" * len(HEAD)]
    return headers + [f"| {mode} | " + " | ".join(map(str, values)) + " |" for mode, values in rows]


def html(overall: dict[str, Row]) -> str:
    rows = table(overall)
    if not rows:
        return ""
    headers = "".join(f'<th scope="col">{label}</th>' for label in HEAD)
    body = []
    for mode, values in rows:
        assert mode in MODES and len(values) == len(HEAD) - 1
        cells = "".join(f"<td>{value}</td>" for value in values)
        body.append(f'<tr><th scope="row">{mode}</th>{cells}</tr>')
    return (f'<section aria-labelledby="coverage"><h2 id="coverage">Falsifier coverage</h2><p>{NOTE}</p>'
            '<div class="table-wrap" tabindex="0" role="region" aria-label="Falsifier coverage">'
            f'<table><thead><tr>{headers}</tr></thead><tbody>{"".join(body)}</tbody></table></div></section>')


def run_dst(root: Path) -> None:
    from ._sim_probe_coverage import simulate

    simulate(root)
