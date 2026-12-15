from __future__ import annotations

import base64
import hashlib
import html
import math
from collections.abc import Callable
from itertools import islice
from typing import Any

_MAX_ROWS = 10_000
_MAX_DRAW_PREVIEW = 12
_VERDICTS = frozenset({"coordination", "capability", "joint", "none", "schelling_leak", "unmeasured"})
_OBSERVATION_COLUMNS = (
    "Run", "Match", "Total tokens", "Sizes", "L1 Solo", "L2 Maj@n", "L3 Pass@n", "Team@k",
    "Swarm Margin", "Matched silent", "Basis and gaps",
)
_CERTIFICATE_COLUMNS = ("Run", "Verdict", "Coordination", "Capability", "Paired control", "Reason")
_CSS = """
:root {
  color-scheme: light dark;
  --bg: #f3f5f9; --panel: #fff; --stripe: #f6f8fc; --ink: #172539;
  --muted: #4a5b70; --line: #cbd4e2; --accent: #244e96; --flag: #7a4508;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #101725; --panel: #182336; --stripe: #1c293e; --ink: #eef4ff;
    --muted: #bac8db; --line: #475774; --accent: #a9cbff; --flag: #ffd58a;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--ink); font: 1rem/1.55 system-ui, sans-serif; }
main { width: min(100%, 94rem); margin: auto; padding: clamp(1rem, 3vw, 2.75rem); }
section { margin-block: 2.5rem; }
h1, h2 { line-height: 1.15; }
h1 { margin: .35rem 0 .75rem; font-size: clamp(2rem, 5vw, 3.4rem); }
h2 { margin: 0 0 .6rem; font-size: 1.45rem; }
p { max-width: 78ch; }
a { color: var(--accent); text-underline-offset: .15em; }
:focus-visible { outline: 3px solid var(--accent); outline-offset: -3px; }
nav ul { display: flex; flex-wrap: wrap; gap: .45rem 1.4rem; padding: 0; list-style: none; }
.kicker { margin: 0; color: var(--accent); font-size: .8rem; font-weight: 750; letter-spacing: .12em; }
.dashboard { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: .8rem; overflow-wrap: anywhere; }
@media (max-width: 46rem) { .dashboard { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 27rem) { .dashboard { grid-template-columns: 1fr; } }
.dashboard > div, .method, .empty, .table-wrap {
  background: var(--panel); border: 1px solid var(--line); border-radius: .75rem;
}
.dashboard > div, .method, .empty { padding: .9rem 1rem; }
.dashboard dt, .muted, .context { color: var(--muted); }
.dashboard dd { margin: .2rem 0 0; font-size: 1.3rem; font-weight: 720; font-variant-numeric: tabular-nums; }
.method p { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: .9rem; font-variant-numeric: tabular-nums; }
caption { padding: .85rem; text-align: left; font-weight: 700; }
th, td { padding: .65rem .52rem; text-align: left; vertical-align: top; border-top: 1px solid var(--line); }
thead th { background: var(--stripe); vertical-align: bottom; }
[aria-labelledby="ladder"] thead th:nth-child(n+3):not(:last-child) { text-align: right; }
tbody tr:nth-child(even) { background: var(--stripe); }
.measure { text-align: right; white-space: nowrap; }
.run, .match, .notes, .paired { overflow-wrap: anywhere; }
.run { min-width: 9rem; }
.match { min-width: 13rem; }
.notes { min-width: 13rem; white-space: pre-wrap; }
.paired { min-width: 10rem; }
.context { display: block; font-size: .85em; font-weight: 400; }
details { margin-top: .55rem; white-space: normal; }
details ul { margin-block: .25rem; padding-inline-start: 1.3rem; }
summary { color: var(--accent); cursor: pointer; }
.badge { display: inline-block; padding: .05rem .5rem; border: 1px solid currentColor; border-radius: 2rem; }
.flag { color: var(--flag); }
tr:target { outline: 2px solid var(--accent); outline-offset: -2px; }
@media print { .table-wrap { overflow: visible; } nav { display: none; } }
"""
_CSS_HASH = "sha256-" + base64.b64encode(hashlib.sha256(_CSS.encode("utf-8")).digest()).decode("ascii")


def _e(value: str) -> str:
    return html.escape(value, quote=True)


def _text(value: str | None) -> str:
    return _e(value) if value else '<span class="muted">unmeasured</span>'


_MISSING = '<span class="muted" role="img" aria-label="unmeasured" title="unmeasured">—</span>'


def _count(value: int | None) -> str:
    if value is None:
        return _MISSING
    assert type(value) is int and value >= 0
    return _e(f"{value:,}")


def _rate(value: float | None) -> str:
    if value is None:
        return _MISSING
    assert 0.0 <= value <= 1.0
    return _e(f"{value:.2%}")


def _margin(value: float | None) -> str:
    if value is None:
        return _MISSING
    assert -1.0 <= value <= 1.0
    return _e(f"{value * 100:+.2f} pp" if value else "0.00 pp")


def _score(value: float | None) -> str:
    if value is None:
        return _MISSING
    assert math.isfinite(value)
    return _e(f"{value:.4g}")


def _run_cells(row: dict[str, Any], index: int, link: str) -> str:
    assert link in ("observation", "certificate") and 1 <= index <= _MAX_ROWS
    label = _text(row["label"])
    return (
        f'<th class="run" scope="row"><a href="#{link}-{index}">{label}</a>'
        f'<span class="context">{_text(row["mode"])}</span></th>'
    )


def _panel(labels: list[str] | None) -> str:
    if not labels:
        return ""
    items = "".join(f"<li>{_text(label)}</li>" for label in islice(labels, _MAX_DRAW_PREVIEW))
    hidden = max(0, len(labels) - _MAX_DRAW_PREVIEW)
    more = f'<span class="context">{_count(hidden)} more not shown</span>' if hidden else ""
    return f"<details><summary>Public draw labels ({_count(len(labels))})</summary><ul>{items}</ul>{more}</details>"


def _observation_row(row: dict[str, Any], index: int) -> str:
    variant = row.get("variant")
    variant_text = f'<span class="context">Variant: {_text(variant)}</span>' if variant else ""
    return (
        f'<tr id="observation-{index}">{_run_cells(row, index, "certificate")}'
        f'<td class="match"><strong>{_text(row["task"])}</strong>'
        f'<span class="context">Version: {_text(row["version"])}</span>{variant_text}'
        f'<span class="context">Model: {_text(row["model"])}</span>'
        f'<span class="context">Cohort: {_text(row["cohort"])}</span></td>'
        f'<td class="measure">{_count(row["budget"])}</td>'
        f'<td class="measure">k: {_count(row["k"])}<br>n: {_count(row["n"])}</td>'
        f'<td class="measure">{_rate(row["solo"])}</td><td class="measure">{_rate(row["maj_n"])}</td>'
        f'<td class="measure">{_rate(row["pass_n"])}</td><td class="measure">{_rate(row["team_k"])}</td>'
        f'<td class="measure">{_margin(row["swarm_margin"])}</td><td class="measure">{_rate(row["silent"])}</td>'
        f'<td class="notes"><strong>Basis: {_text(row["basis"])}</strong>'
        f'<span class="context">{_e(row["reason"]) or "No recorded gaps"}</span>'
        f'{_panel(row.get("panel"))}</td></tr>'
    )


def _certificate_row(row: dict[str, Any], index: int) -> str:
    certificate = row["certificate"]
    verdict = certificate["verdict"]
    assert verdict in _VERDICTS
    tone = {"unmeasured": " muted", "schelling_leak": " flag"}.get(verdict, "")
    reason = _e(certificate["reason"]) or ("No reason recorded" if verdict == "unmeasured" else "No recorded gaps")
    return (
        f'<tr id="certificate-{index}">{_run_cells(row, index, "observation")}'
        f'<td><span class="badge{tone}">{_e(verdict)}</span></td>'
        f'<td class="measure">{_score(certificate["coordination"])}</td>'
        f'<td class="measure">{_score(certificate["capability"])}</td>'
        f'<td class="paired">{_text(certificate["paired"])}</td><td class="notes">{reason}</td></tr>'
    )


def _table(
    rows: list[dict[str, Any]], caption: str, columns: tuple[str, ...], empty: str,
    render_row: Callable[[dict[str, Any], int], str],
) -> str:
    assert len(rows) <= _MAX_ROWS and 0 < len(columns) <= len(_OBSERVATION_COLUMNS)
    if not rows:
        return f'<p class="empty">{_e(empty)}</p>'
    header = "".join(f'<th scope="col">{_e(column)}</th>' for column in columns)
    body = "".join(render_row(row, index) for index, row in enumerate(rows, start=1))
    title = _e(caption)
    return (
        f'<div class="table-wrap" role="region" tabindex="0" aria-label="{title}">'
        f'<table><caption>{title}</caption><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></div>'
    )


def _summary(report: dict[str, Any], row_count: int) -> str:
    interval = report["interval"]
    low, high = interval["low"], interval["high"]
    bounds = _text(None) if low is None and high is None else f"{_margin(low)} to {_margin(high)}"
    return (
        '<dl class="dashboard">'
        f'<div><dt>Runs in scope</dt><dd>{_count(report["runs"])}</dd></div>'
        f'<div><dt>Cohorts</dt><dd>{_count(report["cohorts"])}</dd></div>'
        f'<div><dt>Evaluated runs</dt><dd>{_count(row_count)}</dd></div>'
        f'<div><dt>Tasks with observed margins</dt><dd>{_count(interval["tasks"])}</dd></div>'
        f'<div><dt>Task-average swarm margin</dt><dd>{_margin(interval["margin"])}</dd></div>'
        f'<div><dt>95% bootstrap interval</dt><dd>{bounds}</dd></div></dl>'
        '<p class="muted">The task-clustered bootstrap interval describes uncertainty in the observed margin. '
        'The average gives equal weight to each task with a measured margin. '
        'A dash (—) means unmeasured, not zero or a failed run.</p>'
    )


def render_html(report: dict[str, Any]) -> str:
    rows = report["rows"]
    assert isinstance(rows, list) and len(rows) <= _MAX_ROWS
    observations = _table(
        rows, "Budget ladder per evaluated run", _OBSERVATION_COLUMNS,
        "No evaluated runs in scope. Solo and silent runs serve as controls, not evaluation rows.", _observation_row,
    )
    certificates = _table(
        rows, "Certificate evidence per evaluated run", _CERTIFICATE_COLUMNS,
        "No evaluated runs to certify.", _certificate_row,
    )
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; base-uri 'none'; form-action 'none'; style-src '{_CSS_HASH}'">
<title>Equal-Token Budget Ladder</title><style>{_CSS}</style></head>
<body><main>
<header><p class="kicker">REPO SUITES / EVALUATION REPORT</p><h1>Equal-Token Budget Ladder</h1>
<p>Compare evaluated runs with independent baselines and matched silent controls. The ladder reports observations; the certificate reports separate evidence.</p>
<nav aria-label="Report sections"><ul><li><a href="#method">Matching policy</a></li><li><a href="#ladder">Budget ladder</a></li>
<li><a href="#certificates">Coordination certificates</a></li></ul></nav></header>
<section aria-labelledby="summary"><h2 id="summary">Measurement summary</h2>{_summary(report, len(rows))}</section>
<section aria-labelledby="method"><h2 id="method">Matching policy</h2>
<div class="method"><p>{_text(report["policy"])}</p></div></section>
<section aria-labelledby="ladder"><h2 id="ladder">Observed budget ladder</h2>
<p><strong>L1 Solo</strong> is the single-agent baseline. <strong>L2 Maj@n</strong> grades the answer selected by majority vote across n independent samples.
<strong>L3 Pass@n</strong> measures whether at least one of n independent samples passes.</p>
<p><strong>Team@k</strong> is the evaluated system with k seats. <strong>Swarm Margin</strong> is a signed difference in percentage points.
<strong>Matched silent</strong> reports the matched control without messages. Equal observed use does not establish an equal allowance.
Use the run label to jump to its certificate.</p>
{observations}</section>
<section aria-labelledby="certificates"><h2 id="certificates">Coordination Necessity Certificate</h2>
<p>The verdict summarizes the available evidence. Replay changes the recorded trace but does not regenerate agent decisions.
These labels do not establish that communication caused the outcome. A <code>schelling_leak</code> verdict is a diagnostic flag, not proof of a leak.</p>
{certificates}</section>
</main></body></html>'''
