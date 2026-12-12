from __future__ import annotations

import base64
import hashlib
import html
from collections.abc import Mapping, Sequence
from typing import Any

_MAX_ROWS = 200_000
_BRANCHES = ("original", "counterfactual")
_STEP_COLUMNS = ("Step", "Seat", "Kind", "Operation", "Necessity", "Sufficiency", "Tokens")
_CSS = (
    ":root{color-scheme:light dark;--bg:#f4f6fa;--panel:#fff;--fg:#172033;--muted:#526078;"
    "--line:#cbd4e1;--coord:#235bac;--cap:#8545a6;--pivot:#8a4900;--highlight:#fff3d8;"
    "--add:#18683e;--del:#b42318;--track:#e3e8f1}*{box-sizing:border-box}"
    "body{margin:0;color:var(--fg);background:var(--bg);font:1rem/1.5 system-ui,sans-serif;"
    "font-variant-numeric:tabular-nums;overflow-wrap:anywhere}main{max-width:90rem;margin:auto;padding:2rem}"
    "h1,h2,h3{line-height:1.2;margin:0 0 .65rem}h2{font-size:1.25rem}h3{font-size:1.05rem}"
    "section{margin-top:2rem}header,article,details,.scroll{background:var(--panel);border:1px solid var(--line);"
    "border-radius:.65rem;min-width:0}header,article,details{padding:1rem}header{border-top:.3rem solid var(--coord)}"
    "dl{margin:0;display:flex;flex-wrap:wrap;gap:.45rem 1.5rem}dl div{min-width:0}dd{margin:0;font-weight:600}"
    "dt,.muted{color:var(--muted)}dt{font-size:.85rem}.grid{display:grid;gap:1rem;"
    "grid-template-columns:repeat(auto-fit,minmax(min(100%,24rem),1fr))}"
    ".pivot,.pivotal{background:var(--highlight);border-left:.35rem solid var(--pivot)}"
    ".pivot h3,.pivotal th{color:var(--pivot)}.pivot+article,details+details{margin-top:.7rem}"
    ".coord{color:var(--coord);fill:var(--coord)}.cap{color:var(--cap);fill:var(--cap)}"
    ".bar{display:block;width:100%;height:.75rem;border-radius:.5rem;background:var(--track);margin:.8rem 0}"
    ".scroll{overflow:auto}table{border-collapse:collapse;width:100%;text-align:left}"
    "th,td{padding:.5rem .75rem;vertical-align:top}thead th{white-space:nowrap;color:var(--muted)}"
    "tbody tr,li{border-top:1px solid var(--line)}ol{list-style:none;padding:0;margin:0;overflow:auto;max-height:30rem}"
    "li{padding:.45rem 0}li code{display:block;color:var(--muted)}summary{cursor:pointer;font-weight:600}"
    "pre{margin-bottom:0;background:var(--bg);padding:.75rem;overflow:auto;max-height:30rem;tab-size:4}"
    ".add{color:var(--add)}.del{color:var(--del)}@media(max-width:45rem){main{padding:1rem}}"
    "@media(prefers-color-scheme:dark){:root{--bg:#111621;--panel:#1b2331;--fg:#edf1f8;--muted:#b3bdd0;"
    "--line:#3b4659;--coord:#8bbaff;--cap:#d8a0f4;--pivot:#ffd27b;--highlight:#392d19;"
    "--add:#7fd69b;--del:#ff968a;--track:#354258}}"
)
_CSS_HASH = "sha256-" + base64.b64encode(hashlib.sha256(_CSS.encode("utf-8")).digest()).decode("ascii")
_Fields = tuple[tuple[str, Any], ...]


def _value(value: Any) -> str:
    return "unmeasured" if value is None else str(value)


def _e(value: Any) -> str:
    return html.escape(_value(value), quote=True)


def _facts(fields: _Fields) -> str:
    items = "".join(f"<div><dt>{_e(key)}</dt><dd>{_e(value)}</dd></div>" for key, value in fields)
    return f"<dl>{items}</dl>"


def _text(fields: _Fields) -> str:
    return " · ".join(f"{key}: {_value(value)}" for key, value in fields)


def _summary(report: Mapping[str, Any]) -> _Fields:
    assert all(len(report[key]) <= _MAX_ROWS for key in ("pivots", "seats", "steps", "diffs"))
    assert all(len(report["branches"][name]) <= _MAX_ROWS for name in _BRANCHES)
    return (("Source", report["source"]), ("Mode", report["mode"]), ("Reward", report["reward"]),
            ("Status", report["status"]), ("Label", report["label"]))


def _measured(report: Mapping[str, Any]) -> bool:
    return report["measured"] is True and report["reward"] is not None and report["status"] == "measured"


def _paths(row: Mapping[str, Any]) -> _Fields:
    assert len(row["bundle_paths"]) <= _MAX_ROWS and len(row["claimed_paths"]) <= _MAX_ROWS
    return (("Bundle paths", ", ".join(row["bundle_paths"]) or "none"),
            ("Claimed paths", ", ".join(row["claimed_paths"]) or "none"))


def _pivot_fields(row: Mapping[str, Any]) -> _Fields:
    return (("Seat", row["seat"]), ("Operation", row["op"]), ("Label", row["label"]),
            ("Direction", row["direction"]), ("Tree", row["tree"]), ("Before hash", row["before_hash"]),
            ("After hash", row["after_hash"]), *_paths(row))


def _pivots(rows: Sequence[Mapping[str, Any]], measured: bool) -> str:
    if not measured:
        return '<p class="muted">Pivots are unmeasured.</p>'
    if not rows:
        return '<p class="muted">No pivotal steps.</p>'
    return "".join(
        f'<article class="pivot" data-seq="{_e(row["seq"])}"><h3>Step {_e(row["seq"])} · pivot</h3>'
        f'{_facts(_pivot_fields(row))}</article>' for row in rows
    )


def _seat_fields(row: Mapping[str, Any]) -> _Fields:
    return (("Label", row["label"]), ("Coordination", row["coordination"]), ("Capability", row["capability"]),
            ("Necessity", row["necessity"]), ("Sufficiency", row["sufficiency"]),
            ("Wasted steps", row["wasted_steps"]), ("Wasted tokens", row["wasted_tokens"]))


def _magnitude(value: Any) -> float:
    return abs(value) if isinstance(value, int | float) else 0.0


def _seat(row: Mapping[str, Any], scale: float) -> str:
    assert scale > 0
    coord = 100 * _magnitude(row["coordination"]) / scale
    cap = 100 * _magnitude(row["capability"]) / scale
    label = (f'Seat {row["seat"]}: coordination {_value(row["coordination"])}, '
             f'capability {_value(row["capability"])}')
    return (
        f'<article><h3>Seat {_e(row["seat"])}</h3>'
        f'<svg class="bar" role="img" aria-label="{_e(label)}" viewBox="0 0 100 1" preserveAspectRatio="none">'
        f'<rect class="coord" width="{_e(coord)}" height="1"/>'
        f'<rect class="cap" x="{_e(coord)}" width="{_e(cap)}" height="1"/></svg>'
        f'{_facts(_seat_fields(row))}</article>'
    )


def _seats(rows: Sequence[Mapping[str, Any]]) -> str:
    if not rows:
        return '<p class="muted">No seats recorded.</p>'
    peak = max(_magnitude(row["coordination"]) + _magnitude(row["capability"]) for row in rows)
    scale = max(1.0, peak)
    cards = "".join(_seat(row, scale) for row in rows)
    return ('<p>Bars show the magnitudes of <b class="coord">coordination</b> and '
            f'<b class="cap">capability</b> on a shared scale from 0 to {_e(scale)}.</p>'
            f'<div class="grid">{cards}</div>')


def _step_values(row: Mapping[str, Any]) -> tuple[Any, ...]:
    return (row["seq"], row["seat"], row["kind"], row["op"], row["necessity"], row["sufficiency"], row["tokens"])


def _pivotal(row: Mapping[str, Any], seqs: set[int], measured: bool) -> bool:
    return measured and (row["pivotal"] is True or row["seq"] in seqs)


def _timeline(report: Mapping[str, Any], measured: bool) -> str:
    if not report["steps"]:
        return '<p class="muted">No steps recorded.</p>'
    head = "".join(f'<th scope="col">{name}</th>' for name in _STEP_COLUMNS)
    seqs = {row["seq"] for row in report["pivots"]} if measured else set()
    rows = []
    for row in report["steps"]:
        pivot = _pivotal(row, seqs, measured)
        css = ' class="pivotal"' if pivot else ""
        marker = " · pivot" if pivot else ""
        seq, *values = _step_values(row)
        cells = "".join(f"<td>{_e(value)}</td>" for value in values)
        rows.append(f'<tr{css}><th scope="row">{_e(seq)}{marker}</th>{cells}</tr>')
    return (f'<div class="scroll"><table><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def _branch_step(name: str, row: Mapping[str, Any]) -> str:
    if name == "original":
        return f'Step {row["seq"]} · {row["seat"] or "world"} · {row["kind"]}'
    return f'Step {row["seq"]} · {row["op"]}'


def _branch(name: str, rows: Sequence[Mapping[str, Any]]) -> str:
    items = "".join(f'<li>{_e(_branch_step(name, row))}<code>{_e(row["entry_hash"])}</code></li>' for row in rows)
    body = f'<ol>{items}</ol>' if items else '<p class="muted">No entries recorded.</p>'
    return f'<article><h3>{_e(name.capitalize())} branch</h3>{body}</article>'


def _diff_line(line: str) -> str:
    if line.startswith("+") and not line.startswith("+++"):
        return f'<span class="add">{_e(line)}</span>'
    if line.startswith("-") and not line.startswith("---"):
        return f'<span class="del">{_e(line)}</span>'
    return _e(line)


def _diff_title(row: Mapping[str, Any]) -> str:
    suffix = " (truncated)" if row["truncated"] else ""
    return f'Step {row["seq"]} · unified diff{suffix}'


def _diff(row: Mapping[str, Any]) -> str:
    body = "".join(_diff_line(line) for line in row["text"].splitlines(keepends=True))
    return (f'<details><summary>{_e(_diff_title(row))}</summary>{_facts(_paths(row))}'
            f'<pre><code>{body}</code></pre></details>')


def render_text(report: Mapping[str, Any]) -> str:
    lines = ["Counterfactual replay", _text(_summary(report))]
    measured = _measured(report)
    seqs = set()
    if measured:
        for row in report["pivots"]:
            seqs.add(row["seq"])
            lines.append(f'Step {row["seq"]} · pivot · {_text(_pivot_fields(row))}')
    if not seqs:
        lines.append("No pivotal steps." if measured else "Pivots are unmeasured.")
    lines.extend(f'Seat {row["seat"]} · {_text(_seat_fields(row))}' for row in report["seats"])
    lines.append("Timeline")
    for row in report["steps"]:
        marker = " · pivot" if _pivotal(row, seqs, measured) else ""
        lines.append(_text(tuple(zip(_STEP_COLUMNS, _step_values(row), strict=True))) + marker)
    for name in _BRANCHES:
        lines.append(f"{name.capitalize()} branch")
        lines.extend(f'{_branch_step(name, row)} · {row["entry_hash"]}' for row in report["branches"][name])
    for row in report["diffs"]:
        lines.extend((_diff_title(row), _text(_paths(row)), row["text"]))
    return "\n".join(lines) + "\n"


def render(report: Mapping[str, Any]) -> str:
    summary = _facts(_summary(report))
    measured = _measured(report)
    branches = "".join(_branch(name, report["branches"][name]) for name in _BRANCHES)
    diffs = "".join(_diff(row) for row in report["diffs"]) or '<p class="muted">No diffs recorded.</p>'
    policy = f"default-src 'none'; style-src '{_CSS_HASH}'"
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
        f'<title>Counterfactual replay</title><style>{_CSS}</style></head><body><main>'
        f'<header><h1>Counterfactual replay</h1>{summary}</header>'
        f'<section><h2>Pivotal steps</h2>{_pivots(report["pivots"], measured)}</section>'
        f'<section><h2>Seat blame</h2>{_seats(report["seats"])}</section>'
        f'<section><h2>Timeline</h2>{_timeline(report, measured)}</section>'
        f'<section><h2>Branches</h2><div class="grid">{branches}</div></section>'
        f'<section><h2>Unified diffs</h2>{diffs}</section></main></body></html>\n'
    )
