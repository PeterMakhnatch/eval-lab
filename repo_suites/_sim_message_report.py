from __future__ import annotations

import json
import random
import shutil
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import message_impact, message_report
from .rt_common import canon, sha256_text

Row = message_report.Row
SEEDS = (2026121881, 2026121882, 2026121883)


def receipt(token: str, pattern: str) -> Row:
    assert pattern in message_report.PATTERNS
    original = int(pattern[0])
    files = {k: sha256_text(token + k) for k in message_report.trace_report.ORIGINAL}
    grades = {}
    for arm, bit, removed in zip(message_impact.ARMS, pattern + pattern[0], (0, 2, 5, 0), strict=True):
        grade = int(bit)
        grades[arm] = dict(grade=grade, added=int(grade < original), cleared=int(grade > original),
                           grade_changed=grade != original, failures=1 - grade, removed_events=removed,
                           event_head=sha256_text(token + str(removed)),
                           events_sha256=sha256_text(token + arm) if removed else files["events.jsonl"])
    return dict(schema="repo_suites.message-impact.v1", status="compared", reason="complete",
                limitation=message_impact.LIMITATION, task="ledger-wire-agreement", mode="team",
                orchestration_mode="team-falsify", stored_reward=original, sends=3, receives=2, deliveries=3,
                executable_checks={"unit": True}, grades=grades, image="sha256:" + sha256_text("image"),
                runtime=["Python 3.12", "git 2.46"], grader_source_sha256=sha256_text("source"),
                current_verifier_sha256=sha256_text("verifier"), historical_verifier_sha256=None,
                config_sha256=sha256_text("config"), task_sha256=sha256_text("task"), original_files_sha256=files)


def missing() -> Row:
    return dict(schema="repo_suites.message-impact.v1", status="unmeasured", reason="no_recorded_delivery",
                limitation=message_impact.LIMITATION)


def _cli(*args: str) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = message_report.main(list(args))
    return code, out.getvalue(), err.getvalue()


def _write(path: Path, rows: list[Row]) -> bytes:
    data = "".join(canon(row) + "\n" for row in rows).encode()
    path.write_bytes(data)
    return data


def _reject(root: Path, source: Path, data: bytes) -> None:
    target = root / "rejected.html"
    source.write_bytes(data)
    code, out, err = _cli(str(source), "--json", "--html", str(target))
    assert code == 2 and not out and err and not target.exists()
    assert "SECRET" not in err and str(root) not in err


def _faults(root: Path, source: Path, row: Row, rng: random.Random) -> None:
    faults = [
        ("grades.repeat.grade", 0), ("grades.original.grade", True),
        ("grades.without_messages.added", 25), ("grades.without_messages.removed_events", 2),
        ("grades.without_receives.event_head", row["grades"]["original"]["event_head"]),
        ("grades.without_receives.grade_changed", False), ("grades.without_receives.failures", 0),
        ("grades.original.events_sha256", sha256_text("changed")), ("receives", 4), ("deliveries", False),
        ("sends", 0), ("stored_reward", 0.2), ("task", "</script>SECRET"), ("synthetic_demo", False),
        ("runtime", ["git"]), ("executable_checks", {"unit": False}), ("grades.repeat", 1),
        ("image", "sha256:" + sha256_text("another")), ("current_verifier_sha256", sha256_text("other")),
        ("grader_source_sha256", sha256_text("mixed")), ("historical_verifier_sha256", "SECRET"),
        ("task_sha256", sha256_text("not the same")), ("status", "unmeasured"), ("extras", "SECRET"),
    ]
    rng.shuffle(faults)
    for path, value in faults:
        altered = json.loads(canon(row))
        field = altered
        parts = path.split(".")
        for key in parts[:-1]:
            field = field[key]
        field[parts[-1]] = value
        _reject(root, source, _write(source, [row, altered]))
    for broken in (b"", b"{}\n", b'{"k":"SECRET","k":2}', b"[]", b"\x80", b"\n", b"NaN"):
        _reject(root, source, broken)
    _reject(root, source, _write(source, [dict(missing(), grades=row["grades"])]))


def _text_edit(root: Path, source: Path, seed: int) -> None:
    base = receipt(str(seed), "111")
    control = dict(base["grades"]["original"], grade=0, grade_changed=True, added=1, failures=1,
                   event_head=sha256_text("redaction-head"), events_sha256=sha256_text("redaction-log"))
    row: dict[str, Any] = dict(base, schema=message_report.V2, grades=dict(base["grades"], redacted_text=control),
               redaction_marker=message_report.REDACTED)
    _write(source, [row, receipt(str(seed + 1), "000")])
    report, _ = message_report.summarize(source)
    assert report["text_edits"] == report["text_transitions"]["10"] == 1
    assert report["unique"] == 2 and sum(report["text_transitions"].values()) == 1
    target = root / "extra.html"
    assert _cli(str(source), "--html", str(target))[0] == 0
    assert "redacted_text" in target.read_text(encoding="utf-8")
    for pair in ([base, row, dict(base)], [row, base, dict(row)]):
        _write(source, pair)
        report, cases = message_report.summarize(source)
        assert report["overlapping_versions"] == report["unique"] == report["duplicate_copies"] == 1
        assert report["text_transitions"]["10"] == 1 and cases[0]["schema"] == message_report.V2
        assert cases[0]["lines"] == [1, 2, 3] and pair[cases[0]["line"] - 1] == row
    _write(source, [row, dict(base, stored_reward=0), row])
    report, cases = message_report.summarize(source)
    assert report["conflicting_line_count"] == 3 and report["conflicting"] == 1 and not cases
    assert report["duplicate_copies"] == report["overlapping_versions"] == 0
    changed = dict(row, historical_verifier_sha256=sha256_text("older"))
    _write(source, [changed])
    report, _ = message_report.summarize(source)
    assert report["changed_historical_verifier"] == 1 and report["unknown_historical_verifier"] == 0
    _write(source, [dict(receipt(str(seed), "101"), historical_verifier_sha256=sha256_text("other")),
                    receipt(str(seed + 1), "001")])
    mixed = root / "mixed.html"
    assert _cli(str(source), "--html", str(mixed))[0] == 0
    assert "2 of 2 runs. 1 lost credit and 1 gained it." in mixed.read_text()
    for bad in (dict(row, redaction_marker="SECRET"), dict(row, schema=message_report.V1),
                dict(row, grades=base["grades"]), dict(row, grades=dict(row["grades"], redacted_text=base["grades"]["repeat"]))):
        _reject(root, source, _write(source, [bad]))


def _tagged(base: Row, count: int, flip: bool) -> Row:
    grades = dict(base["grades"])
    if count:
        old = grades["original"]["grade"]
        new = int(not old) if flip else old
        grades["retagged"] = dict(grades["original"], grade=new, grade_changed=flip, added=int(new < old),
                                  cleared=int(new > old), failures=1 - new, event_head=sha256_text("new-tag"),
                                  events_sha256=sha256_text("changed-log"))
    status, reason = ("compared", "complete") if count else ("unmeasured", "no_contract_sends")
    tag = {"from": "contract", "to": "ordinary", "count": count, "status": status, "reason": reason}
    return dict(base, schema=message_report.V3, grades=grades, retag=tag)


def _tag_faults(root: Path, source: Path, row: Row, rng: random.Random) -> None:
    faults = [("count", -1), ("count", 4), ("count", True), ("count", 1.0), ("count", 0), ("status", "unmeasured"),
              ("reason", "no_contract_sends"), ("from", "other"), ("to", "SECRET"), ("extra", True)]
    rng.shuffle(faults)
    for key, value in faults:
        bad = dict(row, retag={**row["retag"], key: value})
        _reject(root, source, _write(source, [bad]))
    grades = row["grades"]
    reduced = {k: v for k, v in grades.items() if k != "retagged"}
    absent = _tagged(row, 0, False)
    for bad in (absent, dict(row, grades=reduced), dict(row, schema=message_report.V2),
                dict(row, grades=dict(grades, retagged=grades["original"])),
                dict(row, grades=dict(grades, retagged=dict(grades["retagged"], removed_events=2)))):
        _reject(root, source, _write(source, [bad]))
    _reject(root, source, _write(source, [dict(missing(), failed_arm="retagged")]))


LINK_DOM = """
"use strict";
const assert=require("assert").strict,location={hash:"#line-1",href:"file:///links.html#line-1"},history={replaceState(){location.hash=""}};
const window={addEventListener(name,fn){this[name]=fn}};
class Element {
 constructor(){this.children=[];this.dataset={};this.value=""}
 get firstElementChild(){return this.children[0]}
 append(item){this.children.push(item)}
 replaceChildren(){this.children=[]}
 setAttribute(k,v){this[k]=v}
 createCaption(){return new Element()}
 querySelector(){return new Element()}
 querySelectorAll(){return []}
 focus(){document.activeElement=this}
 scrollIntoView(){}
}
const nodes=new Map(),pair=new Element();
pair.dataset.pair="110";
const document={
 createElement:()=>new Element(),
 querySelectorAll:selector=>selector==="[data-pair]"?[pair]:[],
 getElementById(id){
  if(id.startsWith("line-"))return nodes.get("results")?.children.find(n=>n.id===id);
  if(!nodes.has(id))nodes.set(id,new Element());
  return nodes.get(id);
 }
};
"""

LINK_STEPS = """
const deep=el("line-"+cases.find(r=>r.lines.includes(1)).line);
assert.equal(page,1);assert(deep.open&&document.activeElement===deep.firstElementChild);
deep.ontoggle();assert.equal(deep.children.length,2);
pair.onclick();
el("search").value="ledger";el("workflow").value="team-falsify";el("different").checked=true;
choice="110";refresh();
assert.equal(page,0);assert.equal(el("results").children.length,2);
const [card,sibling]=el("results").children;
for(const item of [card,sibling]){item.open=true;item.ontoggle()}
const readout=card.children[1],proof=readout.children.find(n=>n.className==="proof");
proof.open=true;
const link=readout.children[readout.children.length-1];
assert.equal(link.href,"#"+card.id);
for(const hash of [link.href,"","#line-99999"]){
 location.hash=hash;window.hashchange();
 assert.equal(pair["aria-pressed"],"true");
 assert.equal(choice,"110");assert.equal(el("search").value,"ledger");
 assert.equal(el("workflow").value,"team-falsify");assert(el("different").checked);
 assert.equal(el("results").children[0],card);assert.equal(el("results").children[1],sibling);
 assert(card.open&&proof.open&&sibling.open&&card.children.length===2);
 assert.equal(document.activeElement,card.firstElementChild);
}
location.hash="#line-2";window.hashchange();
assert(el("line-2").open&&document.activeElement===el("line-2").firstElementChild);
"""


def _links(root: Path, source: Path, seed: int, rng: random.Random) -> None:
    pair = [dict(receipt(f"paired-{seed}-{i}", "110"), stored_reward=0) for i in range(2)]
    edits = [_tagged(_marked(r), 1, True) for r in pair]
    rng.shuffle(edits)
    others = [receipt(f"plain-{seed}-{i}", "111") for i in range(12)]
    _write(source, [pair[0], *others, *edits])
    target = root / "links.html"
    assert _cli(str(source), "--html", str(target))[0] == 0
    text = target.read_text()
    assert "<noscript>" in text and 'id="answer"' in text
    data, js = text.split('id="receipts">', 1)[1].split("</script><script>")
    cases = json.loads(data)["cases"]
    assert len(cases) == 14 and any(row["lines"] == [1, row["line"]] for row in cases[12:])
    node = shutil.which("node")
    if node:
        payload = f'document.getElementById("receipts").textContent={json.dumps(data)};\n'
        script = LINK_DOM + payload + js.split("</script>", 1)[0] + LINK_STEPS
        result = subprocess.run([node, "-"], input=script, text=True, capture_output=True, timeout=10, check=False)
        assert result.returncode == 0, result.stderr[:2000]


def _marked(base: Row) -> Row:
    marker = dict(base["grades"]["original"], event_head=sha256_text("marker"), events_sha256=sha256_text("marked"))
    return dict(base, schema=message_report.V2, grades=dict(base["grades"], redacted_text=marker),
                redaction_marker=message_report.REDACTED)


def _tag_edit(root: Path, source: Path, seed: int, rng: random.Random) -> None:
    base = receipt(f"tag-{seed}", "110")
    tagged = _tagged(base, 2, True)
    text = _marked(base)
    both = _tagged(text, 2, True)
    missing_arm = dict(missing(), schema=message_report.V3, failed_arm="retagged")
    empty = _tagged(receipt(str(seed + 1), "111"), 0, False)
    gained = _tagged(receipt(str(seed + 2), "000"), 1, True)
    for examples in ([tagged, text], [both, text, tagged], [both]):
        mix = [base, empty, gained, missing_arm, *examples, *examples]
        rng.shuffle(mix)
        before = _write(source, mix)
        summary, rows = message_report.summarize(source)
        assert summary["tag_edits"] == 2 and summary["tag_unmeasured"] == summary["unmeasured"] == 1
        assert summary["paired_patterns"]["110"] == summary["paired_edits"] == summary["text_transitions"]["11"] == 1
        assert summary["tag_transitions"] == {"00": 0, "01": 1, "10": 1, "11": 0}
        assert summary["unique"] == 3 and summary["overlapping_versions"] == summary["duplicate_copies"] == len(examples)
        case = next(c for c in rows if c["pattern"] == "110")
        for arm in ("retagged", "redacted_text"):
            assert case["edit_lines"][arm] == [i for i, r in enumerate(mix, 1) if r in examples and arm in r["grades"]]
        assert source.read_bytes() == before
    target = root / "tag.html"
    code, out, err = _cli(str(source), "--html", str(target))
    assert code == 0 and "1 kept credit" in out and "No contract sends in 1" in out and not err
    assert all(key in target.read_text() for key in ('id="tag-move"', 'data-pair="110"', '"paired_edits":1'))
    _tag_faults(root, source, tagged, rng)
    for other in (_tagged(text, 1, True), _tagged(text, 2, False), _tagged(text, 0, False),
                  dict(text, grades=dict(text["grades"], redacted_text=tagged["grades"]["retagged"]))):
        _write(source, [tagged, other, text if "retag" in other else base])
        summary, rows = message_report.summarize(source)
        assert not rows and summary["conflicting_line_count"] == 3 and summary["tag_edits"] == 0


def _control_split(source: Path, seed: int, rng: random.Random) -> None:
    base = dict(receipt(f"{seed}-up", "100"), stored_reward=0)
    tagged = _tagged(base, 1, True)
    marked = _marked(base)
    same = dict(receipt(f"{seed}-pass", "111"), historical_verifier_sha256=base["current_verifier_sha256"])
    down = [dict(receipt(f"{seed}-down-{i}", "010"), stored_reward=1, historical_verifier_sha256=sha256_text(str(i)))
            for i in range(2)]
    conflict = receipt(f"{seed}-conflict", "110")
    other = dict(receipt(f"{seed}-fail", "000"), task="other-task")
    mix = [base, tagged, marked, tagged, same, *down, other, conflict, dict(conflict, stored_reward=0),
           dict(base, synthetic_demo=True), missing()]
    rng.shuffle(mix)
    for order in (mix, mix[::-1]):
        raw = _write(source, order)
        code, out, err = _cli(str(source), "--control-split", "--json")
        assert code == 0 and not err and source.read_bytes() == raw
        report = json.loads(out)
        assert report["schema"] == "repo_suites.message-controls.v1" and report["runs"] == 5
        assert report["recorded_mismatches"] == 3 and report["conflicting_line_count"] == 2
        assert report["overlapping_versions"] == 2 and report["duplicate_copies"] == 1
        assert report["unmeasured"] == report["synthetic_excluded"] == 1
        groups = {(g["stored"], g["replayed"], g["verifier"]): g for g in report["groups"]}
        assert len(groups) == 4 and groups[1, 1, "matched"]["runs"] == groups[0, 0, "unknown"]["runs"] == 1
        assert groups[1, 0, "changed"]["edits"]["without_receives"] == dict(measured=2, lost=0, gained=2)
        assert groups[0, 1, "unknown"]["edits"]["without_receives"] == dict(measured=1, lost=1, gained=0)
        task = report["by_task"][base["task"]]
        assert task["runs"] == 4 and len(task["groups"]) == 4 and task["recorded_mismatches"] == 3
        assert report["by_task"]["other-task"]["recorded_mismatches"] == 0
        for g in task["groups"]:
            assert len(g["control_lines"]) == g["runs"] == 1
            src = order[g["control_lines"][0] - 1]
            assert g["historical_verifier_sha256"] == src["historical_verifier_sha256"]
            if g["verifier"] == "unknown":
                assert g["edits"]["redacted_text"]["changed_lines"] == []
                assert g["edits"]["retagged"]["changed_lines"] == [order.index(tagged) + 1]
        code, text, err = _cli(str(source), "--control-split")
        assert code == 0 and not err and "3 of 5 runs" in text and "2 of 2 edits gained credit" in text
    _write(source, [missing()])
    empty = json.loads(_cli(str(source), "--control-split", "--json")[1])
    assert empty["runs"] == 0 and empty["groups"] == [] and empty["by_task"] == {}
    _write(source, [base, dict(same, current_verifier_sha256=sha256_text("other"))])
    assert _cli(str(source), "--control-split")[0] == 2


def _run(root: Path, seed: int) -> None:
    root.mkdir(parents=True)
    rng = random.Random(seed)
    source, target = root / "input.jsonl", root / "messages.html"
    fixed = [receipt(f"{seed}-{p}", p) for p in message_report.PATTERNS]
    pair = receipt(f"{seed}-conflict", "111")
    mix = [*fixed, dict(fixed[-1]), missing(), dict(missing(), synthetic_demo=True),
           dict(fixed[2], synthetic_demo=True), pair, dict(pair, stored_reward=0)]
    rng.shuffle(mix)
    for rows in (mix, mix[::-1]):
        data = _write(source, rows)
        report, cases = message_report.summarize(source)
        assert report["lines"] == 14 and report["compared"] == 11 and report["synthetic_excluded"] == 2
        assert report["unique"] == 8 and report["unmeasured"] == report["conflicting"] == 1
        assert report["passed_original"] == 4 and report["duplicate_copies"] == 1
        assert report["conflicting_line_count"] == 2 and report["overlapping_versions"] == 0
        assert report["patterns"] == dict.fromkeys(message_report.PATTERNS, 1)
        assert sum(case["copies"] for case in cases) == 9 and source.read_bytes() == data
        assert report["recorded_mismatches"] == 0 and report["unknown_historical_verifier"] == 8
    code, out, err = _cli(str(source), "--json", "--html", str(target))
    assert code == 0 and not err and json.loads(out) == report
    body = target.read_text()
    assert "At least one removal changed the grade in 6 of 8 runs. 3 lost credit and 3 gained it." in body
    assert 'id="cautions"' in body and 'id="page" role="status"' in body and 'tabindex="-1"' in body
    assert "Content-Security-Policy" in body and str(root) not in body and "innerHTML" not in body
    assert _cli(str(source), "--html", str(target))[0] == 2 and target.read_text() == body
    assert _cli(str(source))[0] == 0
    _faults(root, source, fixed[4], rng)
    _text_edit(root, source, seed)
    _tag_edit(root, source, seed, rng)
    _links(root, source, seed, rng)
    _control_split(source, seed, rng)
    _write(source, [missing()])
    assert _cli(str(source), "--html", str(root / "empty.html"))[0] == 0
    assert "No distinct, measured runs to compare." in (root / "empty.html").read_text()
    link = root / "link"
    link.symlink_to(source)
    assert _cli(str(link))[0] == 2


def simulate(root: Path) -> None:
    from . import _sim_delays

    for seed in SEEDS:
        _run(root / str(seed), seed)
    _sim_delays.simulate(root / "delays")
