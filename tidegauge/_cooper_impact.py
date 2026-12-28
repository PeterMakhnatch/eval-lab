from __future__ import annotations

from collections import defaultdict
from html import escape
from typing import Any

from tidegauge import render

Row = dict[str, Any]
LIMIT = ("Each removal uses the original set of measured pairs, minus one group. "
         "Groups can contain related feature pairs. A reversal describes this sample only.")


def _groups(cases: list[Row], key: str, pair: Row) -> list[Row]:
    grouped: dict[str, list[Row]] = defaultdict(list)
    for case in cases:
        grouped[case[key]].append(case)
    total = pair["fail_to_pass"] - pair["pass_to_fail"]
    result: list[Row] = []
    for name, members in sorted(grouped.items()):
        counts = {kind: sum(r["kind"] == kind for r in members) for kind in ("gain", "regression", "unusable")}
        n = len(members) - counts["unusable"]
        delta = counts["gain"] - counts["regression"]
        remaining = pair["paired"] - n
        without = total - delta if remaining else None
        assert 0 <= n <= pair["paired"] and (without is None or abs(without) <= remaining)
        result.append(dict(name=name, measured=n, excluded=counts["unusable"], gains=counts["gain"],
                           regressions=counts["regression"], net=delta if n else None,
                           remaining=remaining, net_without=without,
                           reverses=without is not None and total * without < 0))
    assert sum(r["measured"] for r in result) == pair["paired"]
    assert sum(r["excluded"] for r in result) == pair["excluded"]
    assert sum(r["gains"] for r in result) == pair["fail_to_pass"]
    assert sum(r["regressions"] for r in result) == pair["pass_to_fail"]
    return sorted(result, key=lambda r: (not r["reverses"], -abs(r["net"] or 0), r["name"]))


def build(report: Row) -> Row:
    maps = [{r["case_id"]: r["outcome"] for r in run["records"]} for run in report["runs"]]
    a, b = maps
    pair = report["comparison"]
    ids = sorted(a.keys() & b.keys())
    assert len(ids) == pair["matched"] <= 4096
    cases = []
    for case in ids:
        x, y = a[case], b[case]
        if {x, y} - {"pass", "fail"}:
            kind = "unusable"
        elif x == y:
            kind = "stable"
        else:
            kind = "gain" if y == "pass" else "regression"
        repo, task, _ = case.split("/")
        cases.append(dict(case_id=case, repo=repo, task=f"{repo}/{task}", kind=kind, first=x, second=y))
    return dict(repositories=_groups(cases, "repo", pair), tasks=_groups(cases, "task", pair),
                disk_full=_setup(report["runs"][0], report["runs"][1], cases, pair),
                records=[r for r in cases if r["kind"] != "stable"], note=LIMIT)


def _effect(group: Row) -> str:
    if not group["remaining"]:
        return "No measured pairs remain"
    return f'Net {group["net_without"]:+d} on {render.count(group["remaining"], "remaining pair")}'


def brief(impact: Row) -> list[str]:
    issue = _setup_note(impact["disk_full"])
    lines = [issue] if issue else []
    for key, label in (("repositories", "Repository"), ("tasks", "Task")):
        groups = impact[key]
        if not groups:
            continue
        reversals = [group for group in groups if group["reverses"]]
        checked = sum(bool(g["measured"] and g["remaining"]) for g in groups)
        lines.append(f"{label} removals with a measured comparison   {checked}   Sign reversals   {len(reversals)}")
        lines.extend(f'  Without {g["name"]}   {_effect(g)}' for g in reversals[:5])
    if lines:
        lines.append(LIMIT)
    return lines


def _group_cards(rows: list[Row], members: dict[str, list[Row]]) -> str:
    pieces = []
    for group in rows:
        title = escape(group["name"])
        delta = f'{group["net"]:+d}' if group["measured"] else "unknown"
        note = " · Direction reverses" if group["reverses"] else ""
        output = [f'<details><summary>{title}<b>Net {delta} on {group["measured"]} pairs · '
                  f'{group["gains"]} gained · {group["regressions"]} lost{note}</b></summary>',
                  f'<p>Excluded from this group · {group["excluded"]}. Without this group · {_effect(group)}.</p>']
        for row in members[group["name"]]:
            output.append(f'<code>{escape(row["case_id"])} · {escape(row["first"])} → {escape(row["second"])}</code>')
        pieces.append("".join(output) + "</details>")
    return "".join(pieces)


def html(impact: Row) -> str:
    if not impact["repositories"]:
        return ""
    lines = ['<h2 id="groups">Where did verdicts change?</h2>', f'<p>{LIMIT}</p>']
    for key, field, title in (("repositories", "repo", "Repositories"), ("tasks", "task", "Tasks")):
        members: dict[str, list[Row]] = defaultdict(list)
        for item in impact["records"]:
            members[item[field]].append(item)
        rows = impact[key]
        changed = [g for g in rows if g["reverses"]]
        lines.append(f'<h3>{title}</h3>')
        if changed:
            first = changed[0]
            lines.append(f'<p class="note">Removals that reverse the direction · {len(changed)}. '
                         f'Without {escape(first["name"])} · {_effect(first)}.</p>')
        lines.append('<p>Expand a group to see changed verdicts and cases without two usable results.</p>')
        lines.append(_group_cards(rows, members))
    return "".join(lines)


def _disk_error(feature: Row) -> bool:
    if feature.get("passed") is not False or feature.get("exit_code") not in (1, 2):
        return False
    if feature.get("tests_passed") != 0 or feature.get("tests_failed") != 0:
        return False
    raw = feature.get("test_output")
    if not isinstance(raw, str):
        return False
    text = " ".join(raw.split())
    if any(label in text for label in ("Running tests...", "test session starts", "collected ", "::test_")):
        return False
    stages = ("Feature patch applied successfully.", "Test patch applied successfully.",
              "Installing dependencies... Syncing from uv.lock...", "No space left on device (os error 28)",
              "Cleaning up repository...")
    if not all(text.count(stage) == 1 for stage in stages):
        return False
    positions = [text.index(stage) for stage in stages]
    if positions != sorted(positions):
        return False
    sync = text[positions[2]:positions[3]]
    fails = ("Failed to download", "Failed to install")
    writes = ("failed to flush file", "failed to write to file", "failed to create directory")
    return any(0 <= sync.find(package) < sync.find(write) for package in fails for write in writes)


def blocked(row: Row, outcome: str) -> list[int]:
    if outcome != "fail":
        return []
    features = [row["feature1"], row["feature2"]]
    if any(r.get("passed") is False and not _disk_error(r) for r in features):
        return []
    return [i for i, r in enumerate(features, 1) if r.get("passed") is False]


def _setup(first: Row, second: Row, cases: list[Row], pair: Row) -> Row:
    left, right = ({r["case_id"]: r.get("disk_full_slots", []) for r in run["records"]} for run in (first, second))
    records = []
    for row in cases:
        key = row["case_id"]
        if left[key] or right[key]:
            records.append(dict(case_id=key, first_slots=left[key], second_slots=right[key], kind=row["kind"]))
    relevant = [r for r in records if r["kind"] != "unusable"]
    n = pair["paired"] - len(relevant)
    wins = pair["fail_to_pass"] - sum(r["kind"] == "gain" for r in relevant)
    losses = pair["pass_to_fail"] - sum(r["kind"] == "regression" for r in relevant)
    assert 0 <= wins + losses <= n and min(wins, losses) >= 0
    return dict(records=records, flagged_pairs=len(relevant), remaining=n, gains=wins, regressions=losses,
                net=wins - losses if n else None)


def _setup_note(setup: Row) -> str:
    if not setup["records"]:
        return ""
    counted = setup["flagged_pairs"]
    prefix = (f'Disk space errors during dependency installation appear in {len(setup["records"])} shared cases. '
              f'{counted} have two measured verdicts. ')
    if counted and setup["remaining"]:
        prefix += (f'Setting those pairs aside leaves {setup["remaining"]} pairs, '
                   f'{render.count(setup["gains"], "gain")} and {render.count(setup["regressions"], "regression")} '
                   f'(net {setup["net"]:+d}). ')
    elif counted:
        prefix += "No measured pairs would remain. "
    return prefix + "This log check preserves the recorded scores. It cannot predict a rerun."


def warning(impact: Row) -> str:
    setup = impact["disk_full"]
    if not setup["records"]:
        return ""
    lines = [f'<p class="note flag">{_setup_note(setup)}</p>', '<details><summary>Inspect flagged cases</summary>']
    for row in setup["records"]:
        badges = []
        for index, key in enumerate(("first_slots", "second_slots"), 1):
            if features := row[key]:
                badges.append(f'Run {index} · feature positions {", ".join(map(str, features))}')
        lines.append(f'<code>{escape(row["case_id"])} · {" / ".join(badges)}</code>')
    return "".join(lines) + "</details>"
