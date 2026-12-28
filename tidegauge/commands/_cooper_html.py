from __future__ import annotations

from base64 import b64encode
from hashlib import sha256
from html import escape
from typing import Any

from tidegauge import _cooper_impact
from tidegauge._cooper_trees import exclusion
from tidegauge.commands.overlap import paired_summary

Row = dict[str, Any]
METHOD = {"lead_only": "Lead patch only", "two_applied": "Both patches applied",
          "identical": "Identical patches", "unknown": "Unknown method"}
MATCH = {"lead": "Merge equals the lead tree", "member": "Merge equals the member tree",
         "either": "Merge equals both trees", "neither": "Merge differs from both trees"}
STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f6f5ef;color:#192c34;font:16px/1.5 system-ui,sans-serif}
main{max-width:1024px;padding:30px 5vw 60px;margin:auto;overflow-wrap:anywhere}
header{border-top:4px solid;padding-top:14px}h1,h2,p{margin:0 0 .6em}h1,h2{letter-spacing:-.04em;line-height:1.05}
h1{font-size:clamp(2.4rem,7vw,4rem);margin:.35em 0}h2{font-size:1.75rem;margin-top:1.4em}
small,code,.tag{font:13px/1.5 ui-monospace,monospace}.tag{font-weight:bold;letter-spacing:.08em;text-transform:uppercase}
small,footer,p{color:#43535a}a{color:#006355;text-underline-offset:.22em}code{display:block;user-select:all}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:14px 0}
article,details,.note{background:white;border:1px solid #c7d1cf;border-radius:8px;padding:16px}
details{margin:8px 0}summary{cursor:pointer}summary:hover{color:#006355}summary:focus-visible,a:focus-visible{outline:3px solid #a44b20}
summary b{display:block;margin:.25em 0 0 1.25em}details[open]>summary{margin-bottom:1em}
article strong{display:block;font-size:1.2em;line-height:1.25;margin:.35em 0}
article:first-child{border-top:4px solid #265886}article:last-child{border-top:4px solid #007765}
article small{display:block;margin:.7em 0 .1em}article code{font-size:12px}
.note{background:#e0f1e7;border-color:#a8c9bd}.flag{background:#fff3d8;border-color:#dbc494}
nav{display:flex;gap:18px;flex-wrap:wrap;margin:18px 0}footer{margin-top:28px;border-top:1px solid;padding-top:12px}
@media(max-width:670px){.grid{grid-template-columns:minmax(0,1fr)}details,article{padding:12px}main{padding-top:15px}}
@media print{body{background:white}main{padding:0}article,summary{break-inside:avoid}}
"""


def _field(label: str, value: str) -> str:
    return f"<small>{escape(label)}</small><code>{escape(value)}</code>"


def _receipt(index: int, row: Row, *, reduced: bool = False) -> str:
    label = "Reduced evaluation SHA-256" if reduced else "Evaluation SHA-256"
    method = METHOD[row["method"]]
    status = escape(row["merge_status"].replace("_", " "))
    strategy = escape(row["strategy"])
    return (f'<article><span class="tag">Run {index} · Pass</span><strong>{method}</strong>'
            f'<p>Merge status · {status}<br>Strategy · {strategy}</p>'
            f'{_field(label, row["sha256"])}</article>')


def _demo(example: Row, change: Row) -> str:
    first, second = example["sources"]
    a, b = first["tests_passed"]
    assert [a, b] == second["tests_passed"]
    lines = [f'<p><code>{escape(change["case_id"])}</code></p>',
             f'<p>Both runs report {a} passing tests for one feature and {b} for the other. '
             'Each patch applied on its own. What did the evaluator actually test?</p>',
             '<div class="grid">']
    for index, key in enumerate(("first", "second"), 1):
        lines.append(_receipt(index, change[key], reduced=True))
    lines += ['</div><p class="note">After a merge conflict, the evaluator awarded a pass on the lead patch alone. '
              'The lead could already have included the member’s work. These records cannot assign individual credit.</p>',
              '<details><summary>Check the two original public records</summary>', f'<p>{escape(example["note"])}</p>']
    for i, source in enumerate((first, second), 1):
        assert source["url"].startswith("https://huggingface.co/datasets/CooperBench/team-coop/blob/")
        lines.append(f'<a href="{escape(source["url"])}" rel="noreferrer">Run {i} · Original evaluation</a>')
        lines.append(_field("Original SHA-256", source["sha256"]))
    return "".join([*lines, "</details>"])


def _tree(index: int, row: Row) -> str:
    head = f'<article><span class="tag">Run {index} · Clean pass</span>'
    if row["label"] == "unknown":
        return head + f'<strong>Unknown</strong>{escape(row["reason"])}</article>'
    match = MATCH[row["label"]]
    archive = {"full": "Full diff", "prefix": "First 5,000 characters only"}[row["archive_match"]]
    fields = [_field("Base commit", row["base_commit"])]
    for name in ("lead", "member", "both"):
        title = "Merged" if name == "both" else name.capitalize()
        fields.append(_field(title + " tree", row["trees"][name]))
    for key in ("lead", "member"):
        fields.append(_field(key.capitalize() + " source patch SHA-256", row["source_patch_sha256"][key]))
    return (head + f'<strong>{match}</strong><p>Archive match · {archive}</p>'
            + "".join(fields) + _field("Evaluation SHA-256", row["receipt_sha256"]) + "</article>")


def _card(key: str, title: str, left: str, right: str, expanded: bool) -> str:
    state = " open" if expanded else ""
    return (f'<details{state}><summary>{escape(key)}<b>{escape(title)}</b></summary>'
            f'<div class="grid">{left}{right}</div></details>')


def _trees(report: Row) -> str:
    stats = report["tree_changes"]
    left, right = ({r["case_id"]: r for r in run["trees"]["records"]} for run in report["runs"])
    shared = sorted(left.keys() & right.keys())
    assert len(shared) == stats["matched"] <= 4096
    issues = [(key, reason) for key in shared if (reason := exclusion(left[key], right[key]))]
    assert len(issues) == stats["unknown"] + stats["different_bases"]
    n = stats["comparable"]
    lines = ['<h2 id="trees">Which input matches the merge?</h2>',
             f'<p>Both runs passed with clean merges in {len(shared)} cases. We could compare {n}. '
             f'The matching input changed in {stats["changed"]}.</p>',
             f'<p class="note">In {stats["comparable_same_member"]} comparable pairs, the member submitted the same '
             f'filtered source patch. The matching input changed in {stats["same_member_patch"]} of those pairs.</p>',
             f'<p>Excluded · {stats["different_bases"]} different bases · {stats["unknown"]} unknown. '
             'The comparison uses full Git trees. The saved diff may confirm only a prefix.</p>']
    changes = sorted(stats["records"], key=lambda r: not r["same_member_patch"])
    assert len(changes) == stats["changed"] <= n
    for index, change in enumerate(changes):
        key = change["case_id"]
        same = "Same" if change["same_member_patch"] else "Different"
        title = f'{same} member source patch · {MATCH[change["first"]]} → {MATCH[change["second"]]}'
        lines.append(_card(key, title, _tree(1, left[key]), _tree(2, right[key]), index == 0))
    if issues:
        lines.append('<h3>Excluded pairs</h3>')
    for key, reason in issues:
        lines.append(_card(key, reason, _tree(1, left[key]), _tree(2, right[key]), False))
    lines.append('<p>To test whether a patch was necessary, run the same checks again without it. '
                 'A tree comparison alone cannot answer that question.</p>')
    return "".join(lines)


def _methods(report: Row) -> str:
    pair, changed = report["comparison"], report["changes"]
    count, unknown = pair["pass_to_pass"], report["unresolved"]
    assert len(changed) + unknown <= count <= 4096
    lines = ['<h2 id="methods">Which patch method changed?</h2>',
             f'<p>Of {count} cases that passed twice, {len(changed)} changed method, '
             f'{count - unknown - len(changed)} kept the same method and {unknown} had an unknown method.</p>',
             '<p>Two applied patches can still produce the same files as one patch. '
             'The lead patch can include work from both agents.</p>']
    for i, change in enumerate(changed):
        x, y = change["first"], change["second"]
        title = f'{METHOD[x["method"]]} → {METHOD[y["method"]]}'
        lines.append(_card(change["case_id"], title, _receipt(1, x), _receipt(2, y), i == 0 and "tree_changes" not in report))
    if unknown:
        runs = [{r["case_id"]: r for r in a["records"] if r["outcome"] == "pass"} for a in report["runs"]]
        x_by_key, y_by_key = runs
        missing = sorted(k for k in x_by_key.keys() & y_by_key.keys()
                         if "unknown" in (x_by_key[k]["method"], y_by_key[k]["method"]))
        assert len(missing) == unknown
        lines.append('<h3>Unresolved methods</h3>')
        for key in missing:
            lines.append(_card(key, "Insufficient evidence", _receipt(1, x_by_key[key]), _receipt(2, y_by_key[key]), False))
    return "".join(lines)


def _coverage(report: Row, handoffs: str, checks: str) -> str:
    pair = report["comparison"]
    lines = ['<h2 id="coverage">What was counted?</h2>',
             f'<p>{pair["matched"]} cases in common · {pair["first_only"]} only in run 1 · '
             f'{pair["second_only"]} only in run 2. Of the shared cases, {pair["paired"]} had 2 usable verdicts '
             f'and {pair["excluded"]} were excluded.</p><div class="grid">']
    for i, run in enumerate(report["runs"], 1):
        result, methods = run["outcomes"], run["passed_by_method"]
        lines += [f'<article><span class="tag">Run {i}</span><strong>{result["pass"]} passes among {run["cases"]} cases</strong>',
                  f'<p>{run["saved_passes"]} recorded passes before consistency checks.</p>',
                  f'<p>{result["fail"]} failed · {result["unmeasured"]} unmeasured · {result["error"]} errors · '
                  f'{result["inconsistent"]} inconsistent</p>',
                  '<p>' + "<br>".join(f"{name} · {methods[key]}" for key, name in METHOD.items()) + '</p>']
        if "trees" in run:
            t = run["trees"]
            lines.append(f'<p>Clean merges · {t["full"]} full diff matches · {t["prefix"]} prefix matches · '
                         f'{t["counts"]["unknown"]} unknown</p>')
        lines.append(_field("Case and evaluation index SHA-256", run["sha256"]) + "</article>")
    lines.append("</div>")
    for content, title in ((handoffs, "Member patch in command logs"), (checks, "Saved test counts")):
        if content:
            body = "<br>".join(escape(line) for line in content.splitlines())
            lines.append(f'<details><summary>{title}</summary><code>{body}</code></details>')
    return "".join(lines)


def render(report: Row, status: int, handoffs: str, checks: str) -> str:
    assert len(report["runs"]) == 2 and status in (0, 1, 2)
    digest = b64encode(sha256(STYLE.encode()).digest()).decode()
    policy = f"default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'sha256-{digest}'"
    title = "Which patch passed?"
    lines = ['<!doctype html><html lang="en"><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width,initial-scale=1">',
             f'<meta http-equiv="Content-Security-Policy" content="{policy}">',
             f'<title>{title} · Eval Lab</title><style>{STYLE}</style><body><main>',
             '<header><span class="tag">Eval Lab &nbsp; / &nbsp; CooperBench</span>',
             f'<h1>{title}</h1></header>']
    if status:
        issue = "Incomplete evidence" if status == 2 else "Test counts differ"
        lines.append(f'<p class="note flag">Strict check · {issue} · Exit {status}</p>')
    if "example" in report:
        example, = report["changes"]
        lines.append(_demo(report["example"], example))
    else:
        pair = report["comparison"]
        lines.append(f'<p class="note">{escape(paired_summary(pair))}</p>')
        lines.append(_cooper_impact.warning(report["impact"]))
        lines.append(f'<p>{pair["pass_to_pass"]} cases passed both runs. '
                     'Compare how the evaluator combined the submissions.</p><nav>')
        if "tree_changes" in report:
            lines.append('<a href="#trees">Merged trees</a>')
        if pair["matched"]:
            lines.append('<a href="#groups">Verdict changes</a>')
        lines.append('<a href="#methods">Patch methods</a><a href="#coverage">Coverage</a></nav>')
        if "tree_changes" in report:
            lines.append(_trees(report))
        lines += [_cooper_impact.html(report["impact"]), _methods(report), _coverage(report, handoffs, checks)]
    lines.append('<footer>This report reads saved evidence. It does not run submitted code, change scores or assign credit.</footer></main></body></html>')
    return "\n".join(lines)
