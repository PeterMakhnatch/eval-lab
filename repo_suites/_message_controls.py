from __future__ import annotations

from collections import defaultdict
from typing import Any

from . import message_impact, trace_report

Row = dict[str, Any]
ARMS = (*message_impact.ORDER[1:-1], message_impact.DELAY_ARM)
NOTE = ("Each control uses the unedited log and its repeat. Edit changes are relative to the replay. "
        "Multiple delays can share one run. A score difference alone does not establish its cause. "
        "Unknown means no historical verifier hash was recorded.")


def _status(row: Row) -> str:
    old = row["historical_verifier_sha256"]
    if old is None:
        return "unknown"
    return "matched" if old == row["current_verifier_sha256"] else "changed"


def _edits(rows: list[Row], replayed: int, detail: bool) -> Row:
    result: Row = {}
    for arm in ARMS:
        tested = [row for row in rows if arm in row["grades"]]
        if not tested:
            continue
        changed = [row for row in tested if row["grades"][arm]["grade"] != replayed]
        move = dict(measured=len(tested), lost=len(changed) * replayed, gained=len(changed) * (1 - replayed))
        if detail:
            result[arm] = dict(move, changed_lines=sorted(
                row.get("edit_lines", {}).get(arm, row["lines"])[0] for row in changed))
        else:
            result[arm] = move
    return result


def _groups(cases: list[Row], *, detail: bool) -> list[Row]:
    groups: dict[tuple[int, int, str, str], list[Row]] = defaultdict(list)
    for row in cases:
        old = row["historical_verifier_sha256"] if detail else None
        key = (row["stored_reward"], row["grades"]["original"]["grade"], _status(row), old or "")
        groups[key].append(row)
    out: list[Row] = []
    for (saved, replayed, state, digest), rows in sorted(groups.items()):
        controls: dict[tuple[str, str], int] = {}
        for row in rows:
            files = row["original_files_sha256"]
            controls.setdefault((files["events.jsonl"], files["repo.bundle"]), row["line"])
        group: Row = dict(stored=saved, replayed=replayed, verifier=state, runs=len(controls),
                          edits=_edits(rows, replayed, detail))
        if detail:
            group.update(historical_verifier_sha256=digest or None, control_lines=sorted(controls.values()))
        out.append(group)
    return out


def _counts(cases: list[Row], *, detail: bool) -> Row:
    groups = _groups(cases, detail=detail)
    total = sum(g["runs"] for g in groups)
    flips = sum(g["runs"] for g in groups if g["stored"] != g["replayed"])
    assert 0 <= flips <= total <= len(cases)
    return dict(runs=total, recorded_mismatches=flips, groups=groups)


def split(summary: Row, cases: list[Row]) -> Row:
    assert 0 <= len(cases) <= summary["lines"] <= trace_report.MAX_LINES
    tasks: dict[str, list[Row]] = defaultdict(list)
    for row in cases:
        tasks[row["task"]].append(row)
    by_task = {task: dict(_counts(rows, detail=True), current_verifier_sha256=rows[0]["current_verifier_sha256"])
               for task, rows in sorted(tasks.items())}
    counts = _counts(cases, detail=False)
    assert counts["runs"] == summary.get("unique", summary.get("runs")) == sum(t["runs"] for t in by_task.values())
    assert counts["recorded_mismatches"] == summary["recorded_mismatches"]
    keep = ("lines", "unmeasured", "reasons", "duplicate_copies", "conflicting_line_count", "conflicting_lines",
            "overlapping_versions", "synthetic_excluded", "batch", "unknown_historical_verifier", "changed_historical_verifier")
    return dict(schema="repo_suites.message-controls.v1", source_schema=summary["schema"], by_task=by_task,
                note=NOTE, limitation=summary["limitation"], **counts, **{k: summary[k] for k in keep if k in summary})


def text(report: Row) -> str:
    lines = [f"Saved and unedited replay scores differ in {report['recorded_mismatches']} of {report['runs']} runs.",
             f"Unmeasured {report['unmeasured']}   Demos excluded {report.get('synthetic_excluded', 0)}   "
             f"Conflicting lines excluded {report['conflicting_line_count']}   Duplicate copies {report['duplicate_copies']}",
             "Across tasks, grouped by saved score, replay score and verifier hash status"]
    for group in report["groups"]:
        lines.append(f"Saved {group['stored']} -> replay {group['replayed']}   Verifier {group['verifier']}   "
                     f"{group['runs']} runs")
        effect = "lost" if group["replayed"] else "gained"
        for arm, counts in group["edits"].items():
            lines.append(f"  {arm}   {counts[effect]} of {counts['measured']} edits {effect} credit")
    if report["recorded_mismatches"]:
        lines.append("Tasks with score changes. Run counts include all measured controls for that task.")
    for task, data in report["by_task"].items():
        if not data["recorded_mismatches"]:
            continue
        lines.append(f"{task}   {data['recorded_mismatches']} of {data['runs']} runs changed")
        for group in data["groups"]:
            if group["stored"] != group["replayed"]:
                sample = ", ".join(map(str, group["control_lines"][:5]))
                lines.append(f"  Saved {group['stored']} -> replay {group['replayed']}   Verifier {group['verifier']}   "
                             f"{group['runs']} runs   Example input lines {sample}")
    return "\n".join([*lines, NOTE, report["limitation"]])
