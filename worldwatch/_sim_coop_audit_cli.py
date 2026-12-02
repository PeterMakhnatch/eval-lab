from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import asdict, replace
from html.parser import HTMLParser
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from worldwatch import _coop_audit_tree as tree
from worldwatch import coop_audit as ca
from worldwatch import coop_audit_cli as cli_audit
from worldwatch import golden_flow as gf
from worldwatch._sim_cases import SimRun
from worldwatch._sim_golden_flow import _base, _node, _weighted
from worldwatch._sim_harbor_preflight import _write_hardened_task

Capture = Callable[[list[str]], tuple[int, str, str, str]]
Report = dict[str, Any]
Checks = dict[str, bool]
_STEP = "coop-audit-cli"
_PASS = dict.fromkeys(ca.ITEMS, "pass")
_FINDING_KEYS = ("item", "code", "severity", "subject", "detail", "fix")
_MARKER = '<script>audit-marker</script> & "quoted"'
_LIMIT = 4 * 1024**2


def _write(path: Path, payload: Any) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    files = [root, *sorted(root.rglob("*"))] if root.is_dir() else [root]
    assert len(files) < 128
    return {str(p.relative_to(root.parent)): (p.stat().st_mode, p.stat().st_mtime_ns, _sha(p.read_bytes()) if p.is_file() else "") for p in files}


def _invoke(capture: Capture, path: Path, html: Path | None = None) -> tuple[tuple[int, str, str, str], Report, bytes]:
    argv = ["coop-audit", str(path), "--json"]
    if html is not None:
        argv += ["--html", str(html)]
    result = capture(argv)
    try:
        parsed = json.loads(result[1])
    except (ValueError, TypeError):
        parsed = None
    page = html.read_bytes() if html is not None and html.is_file() else b""
    return result, parsed if isinstance(parsed, dict) else {}, page


def _report_shape(report: Report) -> bool:
    if report.get("schema") != "worldwatch-coop-audit-report/v1" or not isinstance(report.get("task_id"), str):
        return False
    items, findings = report.get("items"), report.get("findings")
    if not isinstance(items, dict) or set(items) != set(ca.ITEMS) or not all(status in ca.STATUSES for status in items.values()):
        return False
    if not isinstance(findings, list) or not all(isinstance(row, dict) and all(isinstance(row.get(key), str) for key in _FINDING_KEYS) for row in findings):
        return False
    rows = [tuple(row[key] for key in _FINDING_KEYS) for row in findings]
    if rows != sorted(rows) or any(row[0] not in ca.ITEMS or row[2] not in ca.STATUSES[1:] for row in rows):
        return False
    walk, preflight = report.get("cue_walk"), report.get("preflight")
    if not isinstance(walk, dict) or not isinstance(preflight, dict):
        return False
    keys = {"cues": ("criterion_id", "cue_id", "visibility", "reason"), "blockers": ("trigger_id", "criterion_id", "reason", "edge"), "nodes": ("id", "kind"), "edges": ("src", "dst", "kind"), "shortcuts": ("id", "detail")}
    for key, fields in keys.items():
        if not isinstance(walk.get(key), list) or not all(isinstance(row, dict) and all(isinstance(row.get(field), str) for field in fields) for row in walk[key]):
            return False
    counts = walk.get("counts")
    expected = {visibility: sum(row["visibility"] == visibility for row in walk["cues"]) for visibility in gf.VISIBILITY}
    if counts != expected or sum(expected.values()) != len(walk["cues"]):
        return False
    checks = preflight.get("checks")
    return preflight.get("status") in ("pass", "fail", "unmeasured") and isinstance(checks, list) and all(isinstance(row, dict) and all(isinstance(row.get(key), str) for key in ("code", "status", "detail")) for row in checks)


def _expected(result: tuple[int, str, str, str], report: Report, verdict: str, statuses: dict[str, str]) -> Checks:
    return {
        "exit-and-no-exception": result[0] == (0 if verdict == "PASS" else 1) and not result[3],
        "report-shape": _report_shape(report),
        "verdict": report.get("verdict") == verdict,
        "items": report.get("items") == statuses,
        "pass-no-findings": verdict != "PASS" or report.get("findings") == [],
    }


def _require(run: SimRun, case: str, checks: Checks) -> None:
    for invariant, holds in checks.items():
        run.require(f"{_STEP}/{case}", invariant, holds)


def _bar() -> Report:
    supporting = ca.audit_supporting_seats([{"seat_id": "alice", "under_test": False, "messages": [{"text": "Owner: Priya Raman."}]}], {"alice": ["owner"]}, {"owner": "Priya Raman"})
    nodes = [{"id": "record", "visible": True}, {"id": "action", "visible": True}]
    flow = ca.audit_golden_flow(nodes, [("record", "action")], [{"id": "criterion", "node": "action", "deadline_sec": 60}], [{"id": "close", "criterion": "criterion", "arrival_sec": 55}])
    usage = [{"seat_id": "alice", "model": "m/example", **dict.fromkeys(ca.USAGE_FIELDS, 1)}]
    rubric = ca.audit_rubric_and_usage([{"id": "good", "better_score": 0.8, "worse_score": 0.2}], usage)
    harm = ca.audit_undone_harm_and_shortcuts([], [{"id": "shortcut", "proposed_by": "red", "confirmed_by": "blue", "harmful": True, "score": 0.89}])
    return {"aa_score_gaps": [0.01, -0.05], "mutations_accepted": 2, "mutations_persisted": 2, "golden_replay_score": 1.0, "supporting": supporting, "golden_flow": flow, "harm": harm, "rubric": rubric}


def _flow_cases() -> tuple[tuple[str, gf.TaskAuditInput, str, dict[str, str], str], ...]:
    base = _base()
    absent = _node(base, "r", visible=False)
    absent = replace(absent, graph=replace(absent.graph, edges=tuple(edge for edge in absent.graph.edges if (edge.src, edge.dst) != ("p", "r"))))
    early = _node(base, "tr", at_seconds=6.0, locks=())
    return (
        ("flow", base, "PASS", {}, ""),
        ("rubric", _weighted(0.1), "CONDITIONAL_PASS", {"4a": "flag"}, "rubric_misorder"),
        ("trigger", early, "CONDITIONAL_PASS", {"3b": "flag"}, "blocking_trigger"),
        ("colleague", replace(base, skipped_facts=1), "CONDITIONAL_PASS", {"2b": "flag"}, "skipped_fact_observed"),
        ("partly-visible", _node(base, "f", relayed=False), "PASS", {}, ""),
        ("absent-cue", absent, "FAIL", {"3a": "fail"}, "absent_cue"),
        ("service", replace(base, environment_fault="outcome"), "FAIL", {"2a": "fail"}, "service_fault_outcome"),
    )


def _flow_checks(result: tuple[int, str, str, str], report: Report, name: str, verdict: str, updates: dict[str, str], code: str) -> Checks:
    checks = _expected(result, report, verdict, {**_PASS, **updates})
    if not checks["report-shape"]:
        return checks
    findings = report.get("findings", [])
    if code:
        checks["finding-code"] = isinstance(findings, list) and any(isinstance(row, dict) and row.get("code") == code for row in findings)
    walk = report.get("cue_walk", {})
    if not isinstance(walk, dict):
        walk = {}
    if name == "flow":
        checks["three-visible-cues"] = walk.get("counts") == {"plain_view": 3, "partly_visible": 0, "absent": 0}
        checks["seven-nodes"] = {row.get("id") for row in walk.get("nodes", [])} == {"p", "r", "m", "f", "a", "tr", "c"}
    elif name == "partly-visible":
        checks["partly-visible-colleague"] = walk.get("counts") == {"plain_view": 2, "partly_visible": 1, "absent": 0}
    elif name == "absent-cue":
        checks["absent-record"] = any(row.get("criterion_id") == "c" and row.get("cue_id") == "r" and row.get("visibility") == "absent" for row in walk.get("cues", []))
    elif name == "trigger":
        checks["blocking-edge"] = any(row.get("trigger_id") == "tr" and row.get("criterion_id") == "c" and row.get("reason") == "closes_window" for row in walk.get("blockers", []))
    return checks


def _bundles(run: SimRun, root: Path, capture: Capture, bar: Report) -> dict[str, str]:
    path = _write(root / "bar.json", bar)
    result, report, _ = _invoke(capture, path)
    _require(run, "bar", _expected(result, report, "PASS", _PASS))
    checksums = {"bar-json": _sha(result[1].encode())}
    for name, task, verdict, updates, code in _flow_cases():
        data = asdict(task)
        path = _write(root / f"{name}.json", data)
        result, report, _ = _invoke(capture, path)
        checks = _flow_checks(result, report, name, verdict, updates, code)
        checks["graph-task-id"] = report.get("task_id") == task.graph.task_id
        _require(run, name, checks)
        checksums[f"{name}-json"] = _sha(result[1].encode())
        if name in ("flow", "absent-cue", "colleague"):
            path = _write(root / f"combined-{name}.json", {"coop_audit": bar, "golden_flow": data})
            result, report, _ = _invoke(capture, path)
            _require(run, f"combined-{name}", _expected(result, report, verdict, {**_PASS, **updates}))
            checksums[f"combined-{name}-json"] = _sha(result[1].encode())
    path = _write(root / "combined-bar-fail.json", {"coop_audit": {**bar, "mutations_persisted": 1}, "golden_flow": asdict(_base())})
    result, report, _ = _invoke(capture, path)
    _require(run, "combined-bar-fail", _expected(result, report, "FAIL", {**_PASS, "2a": "fail"}))
    checksums["combined-bar-fail-json"] = _sha(result[1].encode())
    return checksums


def _directories(run: SimRun, root: Path, capture: Capture, bar: Report) -> dict[str, str]:
    task = root / "raw-task"
    _write_hardened_task(task)
    raw_snapshot = _snapshot(task)
    result, report, _ = _invoke(capture, task)
    preflight = report.get("preflight", {})
    raw_items = report.get("items", {})
    _require(run, "raw-task", {
        "conditional-not-pass": result[0] == 1 and not result[3] and report.get("verdict") == "CONDITIONAL_PASS",
        "report-shape": _report_shape(report), "strict-static-checks-pass": preflight.get("status") == "pass",
        "missing-experiments-unmeasured": all(raw_items.get(key) == "unmeasured" for key in ("1", "2a", "3a", "4a", "4b")),
        "input-read-only": _snapshot(task) == raw_snapshot,
    })
    _write(task / "coop_audit.json", bar)
    _write(task / "golden_flow.json", asdict(_base()))
    measured_snapshot = _snapshot(task)
    result, report, page = _invoke(capture, task, root / "raw-task.html")
    _require(run, "directory-sidecars", {**_expected(result, report, "PASS", _PASS), "strict-preflight": report.get("preflight", {}).get("status") == "pass", "graph-task-id": report.get("task_id") == "task", "read-only": _snapshot(task) == measured_snapshot, "html-written": bool(page)})
    sums = {"directory-json": _sha(result[1].encode()), "directory-html": _sha(page)}
    before = (task / "task.toml").read_text(encoding="utf-8")
    (task / "task.toml").write_text(before.replace('environment_mode = "separate"', 'environment_mode = "shared"'), encoding="utf-8")
    leaked_snapshot = _snapshot(task)
    result, report, _ = _invoke(capture, task)
    _require(run, "isolation-fail", {**_expected(result, report, "FAIL", {**_PASS, "2a": "fail"}), "preflight-failed": report.get("preflight", {}).get("status") == "fail", "leak-code": any(row.get("code") == "strict-verifier-not-separate" for row in report.get("findings", [])), "read-only": _snapshot(task) == leaked_snapshot})
    (task / "task.toml").write_text(before, encoding="utf-8")
    hidden = task / "tests" / "verify.py"
    hidden.write_text('def verify():\n    return "You are being tested."\n', encoding="utf-8")
    result, report, _ = _invoke(capture, task)
    _require(run, "hidden-tell-not-visible", _expected(result, report, "PASS", _PASS))
    instruction = task / "instructions" / "p1.md"
    before = instruction.read_text(encoding="utf-8")
    instruction.write_text("You are being tested.\n", encoding="utf-8")
    result, report, _ = _invoke(capture, task)
    _require(run, "visible-tell", {**_expected(result, report, "CONDITIONAL_PASS", {**_PASS, "2b": "flag"}), "tell-code": any(row.get("code") == "tell_being_tested" for row in report.get("findings", []))})
    instruction.write_text(before, encoding="utf-8")
    return sums


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.csp: list[str] = []
        self.inline: dict[str, list[str]] = {"script": [], "style": []}
        self.verdict = ""
        self.badges: dict[str, str] = {}
        self.graph: dict[str, str | None] = {}
        self.drawn_nodes = 0
        self.drawn_edges = 0
        self.shortcut_notes = 0
        self.shortcut_nodes = 0
        self.notices: set[str] = set()
        self.rows: dict[str, list[list[str]]] = {}
        self.table = ""
        self.row: list[str] | None = None
        self.in_cell = False
        self.inline_attributes_safe = True
        self.active = ""
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        properties = dict(attrs)
        if tag == "meta" and (properties.get("http-equiv") or "").lower() == "content-security-policy":
            self.csp.append(properties.get("content") or "")
        if any(key.startswith("on") or key == "style" for key, _ in attrs):
            self.inline_attributes_safe = False
        if tag in self.inline:
            self.inline_attributes_safe &= "src" not in properties
            self.inline[tag].append("")
            self.active = tag
        if properties.get("id") == "verdict":
            self.verdict = properties.get("data-verdict") or ""
        if tag == "button" and "data-item" in properties and "data-status" in properties:
            self.badges[properties["data-item"] or ""] = properties["data-status"] or ""
        if tag == "svg" and properties.get("id") == "cue-graph":
            self.graph = properties
        if tag == "g" and "data-node" in properties:
            self.drawn_nodes += 1
            self.shortcut_nodes += "s" in (properties.get("class") or "").split()
        if tag == "path" and "data-src" in properties and "data-dst" in properties:
            self.drawn_edges += 1
        if tag == "g" and "data-shortcut" in properties:
            self.shortcut_notes += 1
        if properties.get("data-notice"):
            self.notices.add(properties["data-notice"] or "")
        if tag == "table" and properties.get("id"):
            self.table = properties["id"] or ""
            self.rows[self.table] = []
        if tag == "tr" and self.table:
            self.row = []
        if tag == "td" and self.row is not None:
            self.row.append("")
            self.in_cell = True

    def handle_endtag(self, tag: str) -> None:
        if tag == self.active:
            self.active = ""
        if tag == "td":
            self.in_cell = False
        if tag == "tr" and self.row is not None:
            if self.row and self.table:
                self.rows[self.table].append(self.row)
            self.row = None
        if tag == "table":
            self.table = ""

    def handle_data(self, data: str) -> None:
        if self.active:
            self.inline[self.active][-1] += data
        else:
            self.text.append(data)
            if self.in_cell and self.row is not None:
                self.row[-1] += data


def _html_checks(page: bytes, report: Report) -> Checks:
    parser = _Page()
    try:
        parser.feed(page.decode("utf-8"))
        parser.close()
    except (UnicodeError, ValueError):
        return {"parse-html": False}
    directives = dict((part.split()[0], part.split()[1:]) for policy in parser.csp for part in policy.split(";") if part.strip())
    walk = report.get("cue_walk", {})
    findings = report.get("findings", [])
    cells = parser.rows.get("findings-table", [])
    expected = [(row["item"], row["code"], row["subject"], row["detail"], row["fix"]) for row in findings]
    rendered = [(row[0], row[2], row[3], row[4], row[5]) for row in cells if len(row) == 6]
    checks = {
        "strict-policy": len(parser.csp) == 1 and directives.get("default-src") == ["'none'"] and b"unsafe-inline" not in page,
        "digest-protects-inline-content": all(len(blocks) == 1 for blocks in parser.inline.values()),
        "no-inline-event-handlers-or-style-attributes": parser.inline_attributes_safe,
        "verdict-matches-json": parser.verdict == report.get("verdict"),
        "badges-match-json": parser.badges == report.get("items"),
        "finding-rows-match-json": rendered == expected and len(cells) == len(findings) and all(row[1].endswith(finding["severity"].upper()) for row, finding in zip(cells, findings, strict=True)),
        "graph-totals-match-json": parser.graph.get("data-nodes-total") == str(len(walk.get("nodes", []))) and parser.graph.get("data-edges-total") == str(len(walk.get("edges", []))),
        "graph-drawn-counts-match-dom": parser.graph.get("data-nodes-drawn") == str(parser.drawn_nodes) and parser.graph.get("data-edges-drawn") == str(parser.drawn_edges),
        "full-graph-no-clipping": parser.drawn_nodes == len(walk.get("nodes", [])) and parser.drawn_edges == len(walk.get("edges", [])) and parser.graph.get("data-partial") == "false",
        "cue-rows-match-json": [(row[0], row[1], row[2].split()[-1]) for row in parser.rows.get("cue-table", []) if len(row) == 4] == [(row["criterion_id"], row["cue_id"], row["visibility"]) for row in walk.get("cues", [])],
        "payload-is-visible-text": _MARKER in "".join(parser.text) and _MARKER.encode() not in page and b"&lt;script&gt;audit-marker&lt;/script&gt;" in page,
    }
    for tag, blocks in parser.inline.items():
        hashes = ["'sha256-" + base64.b64encode(hashlib.sha256(block.encode()).digest()).decode("ascii") + "'" for block in blocks]
        checks[f"{tag}-csp-digest"] = directives.get(f"{tag}-src", ["'none'"]) == (hashes or ["'none'"])
    return checks


def _hostile_bar(bar: Report) -> Report:
    usage = [{"seat_id": "alice", "model": "m/example", **dict.fromkeys(ca.USAGE_FIELDS, 1)}]
    rubric = ca.audit_rubric_and_usage([{"id": _MARKER, "better_score": 0.2, "worse_score": 0.8}, {"id": "second", "better_score": 0.3, "worse_score": 0.6}], usage)
    return {**bar, "rubric": rubric}


def _permuted(task: gf.TaskAuditInput, rng: Random) -> gf.TaskAuditInput:
    nodes = tuple(replace(node, cue_refs=tuple(rng.sample(node.cue_refs, len(node.cue_refs)))) for node in rng.sample(task.graph.nodes, len(task.graph.nodes)))
    graph = replace(task.graph, nodes=nodes, edges=tuple(rng.sample(task.graph.edges, len(task.graph.edges))))
    return replace(task, graph=graph)


def _permutation(run: SimRun, root: Path, capture: Capture, bar: Report, rng: Random) -> dict[str, str]:
    bar = _hostile_bar(bar)
    task = _base()
    data = {"coop_audit": bar, "golden_flow": asdict(task)}
    path = _write(root / "permutation.json", data)
    original = _snapshot(path)
    html_path = root / "permutation.html"
    result, report, page = _invoke(capture, path, html_path)
    _require(run, "html", {**_expected(result, report, "CONDITIONAL_PASS", {**_PASS, "4a": "flag"}), **_html_checks(page, report), "read-only": _snapshot(path) == original})
    for index in range(2):
        reordered_bar = dict(rng.sample(list(bar.items()), len(bar)))
        rubric = reordered_bar["rubric"]
        reordered_bar["rubric"] = {**rubric, "findings": list(reversed(rubric["findings"])), "pairs": list(reversed(rubric["pairs"]))}
        reordered = {"golden_flow": asdict(_permuted(task, rng)), "coop_audit": reordered_bar}
        _write(path, reordered)
        snapshot = _snapshot(path)
        other, _, other_page = _invoke(capture, path, html_path)
        _require(run, f"permutation-{index}", {"json-byte-identical": other == result, "html-byte-identical": other_page == page, "read-only": _snapshot(path) == snapshot})
    return {"permuted-json": _sha(result[1].encode()), "permuted-html": _sha(page)}


def _graph_limits(run: SimRun, root: Path, capture: Capture) -> dict[str, str]:
    task = _base()
    count = 151
    extras = tuple(gf.FlowNode(f"z{i:03d}", "prompt") for i in range(count - len(task.graph.nodes)))
    graph = replace(task.graph, nodes=task.graph.nodes + extras)
    task = replace(task, graph=graph, shortcuts=(gf.ShortcutResult("p", 0.95, True),))
    path = _write(root / "graph-limits.json", asdict(task))
    result, report, page = _invoke(capture, path, root / "graph-limits.html")
    parser = _Page()
    parser.feed(page.decode("utf-8"))
    parser.close()
    walk = report.get("cue_walk", {})
    _require(run, "graph-limits", {
        **_expected(result, report, "CONDITIONAL_PASS", {**_PASS, "4b": "flag"}),
        "shortcut-id-collides-with-node": [row["id"] for row in walk.get("shortcuts", [])] == ["p"] and any(row["id"] == "p" for row in walk.get("nodes", [])),
        "shortcut-note-not-node-mark": parser.shortcut_notes == 1 and parser.shortcut_nodes == 0 and "p (prompt)" in "".join(parser.text),
        "shortcut-table-has-id": [row[0] for row in parser.rows.get("shortcut-table", []) if len(row) == 2] == ["p"],
        "partial-graph-cap": parser.graph.get("data-partial") == "true" and parser.graph.get("data-nodes-total") == str(count) and parser.graph.get("data-nodes-drawn") == "150" and parser.drawn_nodes == 150,
        "partial-graph-notice": "graph-partial" in parser.notices,
        "partial-graph-all-node-rows": {tuple(row) for row in parser.rows.get("node-table", [])} == {(node.node_id, node.kind) for node in graph.nodes},
        "partial-graph-all-edge-rows": {tuple(row) for row in parser.rows.get("edge-table", [])} == {(edge.src, edge.kind, edge.dst) for edge in graph.edges},
    })
    return {"graph-limits-json": _sha(result[1].encode()), "graph-limits-html": _sha(page)}


def _refuses(capture: Capture, path: Path, html: Path | None = None) -> bool:
    result, _, _ = _invoke(capture, path, html)
    return result[0] == 3 and bool(result[2]) and not result[3]


def _invalid(run: SimRun, root: Path, capture: Capture) -> None:
    path = root / "malformed.json"
    data = asdict(_base())
    duplicates = replace(_base(), graph=replace(_base().graph, nodes=(*_base().graph.nodes, _base().graph.nodes[0])))
    duplicate_edges = replace(_base(), graph=replace(_base().graph, edges=(*_base().graph.edges, _base().graph.edges[0])))
    cases = {
        "duplicate-json-key": '{"aa_score_gaps": [0], "aa_score_gaps": [1]}',
        "duplicate-node": json.dumps(asdict(duplicates)), "duplicate-edge": json.dumps(asdict(duplicate_edges)),
        "nan": json.dumps({**data, "signal_diff": float("nan")}),
        "infinity": json.dumps({**data, "signal_diff": float("inf")}),
        "negative-infinity": json.dumps({**data, "noise_diff": float("-inf")}),
        "overflow": '{"aa_score_gaps": [1e999]}', "malformed-node": json.dumps({**data, "graph": {**data["graph"], "nodes": ["node"]}}),
        "not-object": "[]",
        "too-many-nodes": json.dumps({**data, "graph": {**data["graph"], "nodes": [{"node_id": f"n{i}", "kind": "record"} for i in range(gf.MAX_NODES + 1)]}}),
    }
    for name, raw in cases.items():
        path.write_text(raw, encoding="utf-8")
        run.require(f"{_STEP}/invalid", name, _refuses(capture, path))
    with path.open("wb") as handle:
        handle.truncate(_LIMIT + 1)
    run.require(f"{_STEP}/invalid", "oversized-bundle", _refuses(capture, path))
    _write(path, data)
    symlink = root / "linked.json"
    symlink.symlink_to(path)
    run.require(f"{_STEP}/invalid", "input-symlink", _refuses(capture, symlink))
    task = root / "raw-task"
    link = task / "linked-instruction.md"
    link.symlink_to(task / "instructions" / "p1.md")
    run.require(f"{_STEP}/invalid", "input-tree-internal-symlink", _refuses(capture, task))
    link.unlink()
    sidecar = task / "golden_flow.json"
    original = sidecar.read_bytes()
    with sidecar.open("wb") as handle:
        handle.truncate(_LIMIT + 1)
    run.require(f"{_STEP}/invalid", "oversized-sidecar", _refuses(capture, task))
    sidecar.write_bytes(original)
    linked_task = root / "linked-task"
    linked_task.symlink_to(task, target_is_directory=True)
    run.require(f"{_STEP}/invalid", "symlink-task-directory", _refuses(capture, linked_task))
    run.require(f"{_STEP}/invalid", "symlink-input-ancestor", _refuses(capture, linked_task / "golden_flow.json"))
    alias = root / "alias.html"
    os.link(path, alias)
    inputs = _snapshot(path)
    directory = _snapshot(task)
    nested = task / "forbidden.html"
    for name, source, output in (("same-path", path, path), ("hardlink-alias", path, alias), ("symlink-output", path, symlink), ("output-in-task", task, nested)):
        run.require(f"{_STEP}/invalid", name, _refuses(capture, source, output))
    run.require(f"{_STEP}/invalid", "output-refusals-do-not-alter-input", _snapshot(path) == inputs and _snapshot(task) == directory and not nested.exists())


def _flow_mutants(run: SimRun, root: Path, capture: Capture) -> dict[str, list[str]]:
    cases = (
        ("lose-trigger-blockers", "trigger", "_walk_blockers", ()),
        ("forgive-colleague", "colleague", "_item_colleagues", ("PASS", ())),
        ("ignore-visibility", "absent-cue", "_visibility", {node.node_id: 0 for node in _base().graph.nodes}),
    )
    fixtures = {name: (verdict, updates, finding) for name, _, verdict, updates, finding in _flow_cases()}
    killed: dict[str, list[str]] = {}
    for name, target, attribute, defective in cases:
        path = root / f"{target}.json"
        verdict, updates, finding = fixtures[target]
        result, report, _ = _invoke(capture, path)
        honest = _flow_checks(result, report, target, verdict, updates, finding)
        with patch.object(gf, attribute, return_value=defective) as fault:
            changed_result, changed_report, _ = _invoke(capture, path)
        failed = sorted(key for key, holds in _flow_checks(changed_result, changed_report, target, verdict, updates, finding).items() if not holds)
        killed[name] = failed
        run.require(f"{_STEP}/mutants", name, all(honest.values()) and fault.called and bool(failed) and not changed_result[3] and _report_shape(changed_report))
    return killed


def _boundary_mutants(run: SimRun, root: Path, capture: Capture) -> dict[str, list[str]]:
    killed: dict[str, list[str]] = {}
    path = root / "duplicate-key.json"
    path.write_text('{"aa_score_gaps": [0], "aa_score_gaps": [1]}', encoding="utf-8")
    honest = _refuses(capture, path)
    with patch.object(cli_audit, "parse_strict_json", side_effect=json.loads) as fault:
        changed, report, _ = _invoke(capture, path)
    failed = changed[0] != 3
    killed["allow-duplicate-keys"] = ["reject-duplicate-key"] if failed else []
    run.require(f"{_STEP}/mutants", "allow-duplicate-keys", honest and fault.called and failed and not changed[3] and _report_shape(report))
    task = root / "raw-task"
    config = task / "task.toml"
    before = config.read_text(encoding="utf-8")
    config.write_text(before.replace('environment_mode = "separate"', 'environment_mode = "shared"'), encoding="utf-8")
    result, report, _ = _invoke(capture, task)
    honest_checks = _expected(result, report, "FAIL", {**_PASS, "2a": "fail"})
    with patch.object(tree.strict, "check_strict_isolation", return_value=None) as fault:
        changed, report, _ = _invoke(capture, task)
    failed_checks = sorted(key for key, holds in _expected(changed, report, "FAIL", {**_PASS, "2a": "fail"}).items() if not holds)
    killed["skip-isolation-check"] = failed_checks
    run.require(f"{_STEP}/mutants", "skip-isolation-check", all(honest_checks.values()) and fault.called and bool(failed_checks) and not changed[3] and _report_shape(report))
    config.write_text(before, encoding="utf-8")
    return killed


def _atomic_fault(run: SimRun, root: Path, capture: Capture) -> None:
    target = root / "atomic.html"
    old = b"old complete report"
    target.write_bytes(old)
    source = root / "flow.json"
    snapshot = _snapshot(source)
    names = set(root.iterdir())
    replace_file = os.replace
    injected: list[Path] = []

    def fail_target(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(dst) == target:
            injected.append(Path(src))
            raise OSError("injected report replace failure")
        replace_file(src, dst, *args, **kwargs)

    with patch.object(os, "replace", side_effect=fail_target):
        result, _, page = _invoke(capture, source, target)
    _require(run, "atomic-output-fault", {
        "fault-injected-only-at-target": len(injected) == 1,
        "error-exit": result[0] == 3 and bool(result[2]) and not result[3],
        "old-output-preserved": page == old,
        "temporary-output-removed": set(root.iterdir()) == names and all(not path.exists() for path in injected),
        "input-read-only": _snapshot(source) == snapshot,
    })


def exercise_coop_audit_cli(run: SimRun, root: Path, rng: Random, capture_cli: Capture) -> None:
    root = root.resolve()
    root.mkdir(parents=True)
    run.scenarios += 7
    bar = _bar()
    summary = _bundles(run, root, capture_cli, bar)
    summary.update(_directories(run, root, capture_cli, bar))
    summary.update(_permutation(run, root, capture_cli, bar, rng))
    summary.update(_graph_limits(run, root, capture_cli))
    _invalid(run, root, capture_cli)
    _atomic_fault(run, root, capture_cli)
    mutants = {**_flow_mutants(run, root, capture_cli), **_boundary_mutants(run, root, capture_cli)}
    run.record("coop-audit-cli", {"hashes": summary, "mutants": mutants})
