from __future__ import annotations

import re
from html import escape
from pathlib import Path

from . import rescue_grade as grader

STYLE = """
:root{color-scheme:light dark;--bg:#f5f5f0;--card:#fff;--ink:#172e2d;--sub:#4d6260;--line:#c8d4d1;
--win:#d9f5e9;--loss:#ffe3d6;--none:#edf0f2;--green:#00674b;--red:#992f14}
@media(prefers-color-scheme:dark){:root{--bg:#101b1b;--card:#192728;--ink:#ebf5f1;--sub:#b1c5c0;
--line:#435859;--win:#153d34;--loss:#4d2a21;--none:#2e3a3b;--green:#8ae7c2;--red:#ffb99d}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,sans-serif}
main{max-width:1080px;margin:auto;padding:36px 24px}
header,footer,.legend{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px}
header,footer{font-size:14px;color:var(--sub)}header{padding-bottom:14px;border-bottom:1px solid var(--line)}
h1,h2,p{margin:0}h1{font-size:clamp(30px,5vw,54px);letter-spacing:-.045em;line-height:1.1;margin:27px 0 13px}
h2{font-size:21px;letter-spacing:-.025em}p,small,footer{color:var(--sub)}p{max-width:75ch}
b,strong{color:var(--ink)}code{font-size:13px;overflow-wrap:anywhere;display:block;margin-top:4px}
.layout,.stats{display:grid;gap:16px;margin:22px 0}.layout{grid-template-columns:1.1fr 1fr}
.stats{grid-template-columns:repeat(3,1fr)}.stats b{display:block;font-size:24px;letter-spacing:-.02em}
article,.panel,.stats div{min-width:0;border:1px solid var(--line);border-radius:15px;
background:var(--card);padding:20px}.stats div{padding:15px 20px}
.grid{display:grid;gap:5px;margin:15px 0;text-align:center;align-items:center}
.grid a,.grid span{font:600 15px/2.5 ui-monospace,monospace}.grid a{text-decoration:none;border-radius:6px}
.pass{background:var(--win);color:var(--green)}.fail{background:var(--loss);color:var(--red)}
.unknown{background:var(--none);color:var(--sub)}.original{box-shadow:inset 0 0 0 1px var(--sub)}
a{color:var(--green);text-underline-offset:3px}a:focus-visible{outline:3px solid var(--ink);outline-offset:2px}
.grid a:hover{outline:2px solid var(--ink)}.legend{justify-content:start;font-size:13px}
.legend span,.badge{padding:4px 9px;border-radius:6px;font-weight:600}
.check{border-top:1px solid var(--line);padding:10px 0}
article{display:none;scroll-margin-top:20px}article:target,.records:not(:has(:target)) article:first-child{display:block}
.records{min-width:0}article p,.panel p{margin:10px 0}article h2{margin:11px 0}
footer{margin-top:22px;padding-top:16px;border-top:1px solid var(--line)}
@media(max-width:790px){.layout{grid-template-columns:1fr}.layout,.stats{gap:9px}
main{padding:20px 14px}.stats div{padding:10px}.stats b{font-size:20px}.stats small{font-size:12px}
article,.panel{padding:15px}.grid{gap:3px}.grid a,.grid span{font-size:13px}}
.repeats{margin-bottom:16px}.repeats a{color:var(--green)}.repeats summary{cursor:pointer;font-weight:600}
.repeats ul{padding-left:20px}.repeats li{margin:8px 0;overflow-wrap:anywhere}
@media print{article,.records:not(:has(:target)) article{display:block;break-inside:avoid;margin:10px 0}
.layout{display:block}.panel{break-inside:avoid}}
"""
OUTCOMES = {True: ("pass", "✓", "Pass"), False: ("fail", "×", "Fail"), None: ("unknown", "?", "Unknown")}


def _cell(author: int, receiver: int, value: bool | None) -> str:
    style, glyph, label = OUTCOMES[value]
    if author == receiver:
        style += " original"
    detail = f"Author {author}, receiver {receiver}, {label}"
    return (f'<a href="#p{author}-{receiver}" class="{style}" aria-label="{detail}" '
            f'title="{detail}">{glyph}</a>')


def _grid(matrix: list[list[bool | None]]) -> str:
    size = len(matrix)
    assert 2 <= size <= 8
    cells = ["<span>↘</span>"] + [f"<span>{i}</span>" for i in range(size)]
    for i, row in enumerate(matrix):
        assert len(row) == size
        cells.append(f"<span>{i}</span>")
        cells.extend(_cell(i, j, score) for j, score in enumerate(row))
    return (f'<div class="grid" style="grid-template-columns:repeat({size + 1},minmax(0,1fr))">'
            + "".join(cells) + "</div>")


def _check(group: grader.Result) -> str:
    title = escape(group["check"])
    label = escape(group["status"])
    failures = "".join(f"<code>{escape(test)}</code>" for test in group["failed"])
    return f'<div class="check"><b>{title}</b> · {label}{failures}</div>'


def _wire(test: grader.Result | None) -> str:
    if test is None:
        return ""
    accepted = test["canonical"] + len(test["accepted_noncanonical"])
    own = escape(test["self_frames"]["status"]) if "self_frames" in test else "not recorded"
    status = escape(test["status"])
    coverage = f"{accepted} of {test['probes']} inputs confirmed accepted."
    if accepted == 0:
        coverage += " No accepted input demonstrated byte identity."
    return (f'<div class="check"><b>Separate ledger checks</b><p>{coverage}</p>'
            f"Accepted byte identity · {status}<br>Writer’s own examples · {own}</div>")


def _record(item: grader.Result, matrix: list[list[bool | None]]) -> str:
    i, j = item["author"], item["receiver"]
    style, _, label = OUTCOMES[item["passed"]]
    assert item["passed"] is matrix[i][j]
    assert re.fullmatch("[a-f0-9]{64}", item["patch"])
    original = OUTCOMES[matrix[j][j]][2].lower()
    change = "Original pairing" if i == j else f"Substitution · Original grade was {original}"
    checks = "".join(_check(group) for group in item["checks"])
    match = f'<a href="#p{j}-{j}">Inspect original pair</a>' if i != j else ""
    return (f'<article id="p{i}-{j}" tabindex="-1"><span class="badge {style}">{label}</span>'
            f"<h2>Author {i} → Receiver {j}</h2><p>{change}</p>{checks}{_wire(item['diagnostic'])}"
            f'<div class="check"><small>Combined patch · SHA-256</small><code>{item["patch"]}</code></div>'
            f"{match}</article>")


def _statistics(report: grader.Result) -> str:
    summary = report["summary"]
    items = []
    for key, label in (("matched", "Original pairs"), ("swapped", "Substitutions")):
        row = summary[key]
        count = row["pass"] + row["fail"]
        result = f'{row["pass"]} / {count}' if count else "—"
        items.append(f'<div><small>{label}</small><b>{result}</b>'
                     f'<small>Passed · {row["unknown"]} unknown</small></div>')
    losses = f'{summary["lost_pass"]} / {summary["assessable"]}' if summary["assessable"] else "—"
    items.append(f'<div><small>Receivers that lost a pass</small><b>{losses}</b>'
                 '<small>Among assessable receivers</small></div>')
    return '<div class="stats">' + "".join(items) + "</div>"


def _replays(report: grader.Result) -> str:
    from ._rescue_swap_repeats import inspect_repeats

    audit = inspect_repeats(report)
    if not audit["repeated_patches"]:
        return ""
    links = []
    for group in audit["groups"]:
        cells = []
        for name, label in (("passing", "Pass"), ("failing", "Fail"), ("unknown", "Unknown")):
            for i, j in group[name]:
                cells.append(f'<a href="#p{i}-{j}">{label} {i} → {j}</a>')
        links.append(f'<li><code>{group["patch"][:12]}</code> · {" · ".join(cells)}</li>')
    heading = ("Same code, different verdicts" if audit["opposite_verdicts"] else "Repeated code")
    caution = ("Check these replays before attributing a failure to a teammate. "
               "The report cannot explain why identical code received different grades."
               if audit["opposite_verdicts"] else "Each repeated patch counts once in the list below.")
    return (f'<section class="panel repeats"><h2>{heading}</h2>'
            f'<p>{audit["distinct_patches"]} distinct patches across {audit["replays"]} replays. '
            f'{audit["repeated_patches"]} repeated. {audit["opposite_verdicts"]} have both a pass and a failure. '
            f'{audit["incomplete"]} include an unknown grade.</p><p>{caution}</p>'
            f'<details><summary>Compare repeated patches</summary><ul>{"".join(links)}</ul></details></section>')


def render(path: Path) -> str:
    from ._rescue_swap_record import read_report

    report = read_report(path)
    task = escape(report["task"])
    matrix = report["matrix"]
    count = len(matrix)
    evidence = sorted(report["evidence"], key=lambda cell: (cell["author"], cell["receiver"]))
    lead = next((x for x in evidence if x["passed"] is False
                 and matrix[x["receiver"]][x["receiver"]] is True), evidence[0])
    pairs = [lead] + [x for x in evidence if x is not lead]
    panels = "".join(_record(item, matrix) for item in pairs)
    marks = "".join(f'main:has(#p{i}-{j}:target) .grid a[href="#p{i}-{j}"]'
                    '{outline:3px solid var(--ink);outline-offset:-3px}'
                    for i in range(count) for j in range(count))
    marks += (f'main:not(:has(:target)) .grid a[href="#p{lead["author"]}-{lead["receiver"]}"]'
              '{outline:3px solid var(--ink);outline-offset:-3px}')
    source = "Built-in references" if report["references"] else "Saved candidates"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>Teammate swap · {task}</title><style>{STYLE}{marks}</style></head>
<body><main><header><strong>Eval Lab / Teammate swap</strong><span>{source} · {count**2} replays</span></header>
<h1>{task}</h1>
<p>Keep one receiver’s file fixed and replace its teammate’s file. Each column follows the same receiver.
A receiver loses a pass if the original pair passed and at least one substitute failed.</p>
{_statistics(report)}
{_replays(report)}
<div class="layout"><div class="panel"><h2>Choose a pairing</h2>
<p>Author rows ↓ · Receiver columns →</p>{_grid(matrix)}
<div class="legend"><span class="pass">✓ Pass</span><span class="fail">× Fail</span>
<span class="unknown">? Unknown</span></div>
<p>Outlined diagonal cells are the original pairs. Numbers follow the order of the input files, starting at 0.</p>
<small>{report["unique_receivers"]} distinct receiver files across {count} pairs.</small></div>
<div class="records">{panels}</div></div>
<p>Pass rates exclude unknown scores. Receivers need a confirmed original pass and either a failing swap
or all swaps measured to count as assessable. The cells reuse code and are not independent trials.</p>
<footer>Saved report · Structural checks cannot verify who wrote the code or rerun a grade.</footer>
</main></body></html>"""
