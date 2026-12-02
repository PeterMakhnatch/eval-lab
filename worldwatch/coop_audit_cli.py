from __future__ import annotations

import hashlib
import os
import re
import stat
from operator import itemgetter
from pathlib import Path
from typing import Any

from seatcore.io import check_no_symlink_ancestors
from worldwatch._coop_audit_flow import flow_evidence
from worldwatch._coop_audit_html import ITEM_LABELS, render_coop_audit_html
from worldwatch._coop_audit_tree import directory_evidence
from worldwatch._io import atomic_write_text, read_regular_bytes
from worldwatch.coop_audit import (
    ITEMS,
    MAX_ROWS,
    STATUSES,
    CoopAuditInputError,
    evaluate_coop_audit_bar,
)
from worldwatch.golden_flow import VISIBILITY
from worldwatch.model import MAX_REPORT_JSON_NODES, InputError, canonical_json, parse_strict_json

_SCHEMA = "worldwatch-coop-audit-report/v1"
_MAX_JSON_BYTES = 4 * 1024 * 1024
_MAX_FINDINGS = 65_536
_FINDING_KEYS = ("item", "code", "severity", "subject", "detail", "fix")
_BAR_KEYS = frozenset({"aa_score_gaps", "aa_tolerance", "mutations_accepted", "mutations_persisted", "task_digest", "supporting", "golden_flow", "golden_replay_score", "harm", "rubric"})
_FIXES = {
    "1": "Run paired A/A controls and compare the score gaps with the tolerance.",
    "2a": "Check that each accepted mutation persists in the service log.",
    "2b": "Review the supporting-seat script against its required facts and remove evaluation cues.",
    "3a": "Trace each criterion to an available cue and replay the intended solution for full credit.",
    "3b": "Check the trigger's criterion and allow enough time to act before the deadline.",
    "4a": "Grade a better and a worse trace; correct any reversed scoring order.",
    "4b": "Independently verify shortcut scores and grade harmful actions even if they are undone.",
}
_FLOW_FIXES = {
    "noise_dominates": "Repeat the controls and establish a signal greater than the measured noise before launch.",
    "service_fault_outcome": "Repair the service and repeat the run whose outcome changed.",
    "service_fault_partial": "Repair the service and repeat the affected check.",
    "absent_cue": "Give the acting seat a visible cue or a reachable pointer to the colleague who holds it.",
    "broken_path": "Restore a reachable sequence of actions that satisfies this criterion.",
    "replay_below_full_credit": "Replay the intended actions and repair the task or grader until the replay earns full credit.",
}


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InputError(f"{field} must be a JSON object")
    return value


def _safe_path(path: Path) -> Path:
    absolute = path.absolute()
    if len(absolute.parts) > 128:
        raise InputError("path exceeds 128 components")
    if any(not part.isprintable() for part in absolute.parts):
        raise InputError("path contains a non-printable character")
    error = check_no_symlink_ancestors(absolute, root=Path(absolute.anchor))
    if error or absolute.is_symlink():
        raise InputError(error or f"{path.name} is a symlink")
    return absolute


def _read_object(path: Path, expected_digest: str | None = None) -> dict[str, Any]:
    record, error = read_regular_bytes(path, max_bytes=_MAX_JSON_BYTES, root=Path(path.anchor))
    if error or record is None:
        raise InputError(error or f"missing input: {path.name}")
    if expected_digest is not None and hashlib.sha256(record.data).hexdigest() != expected_digest:
        raise InputError(f"{path.name} changed during the tree audit")
    try:
        text = record.data.decode("utf-8")
        value = parse_strict_json(text)
        if re.search(r"\\u[dD][89a-fA-F]", text):
            canonical_json(value).encode("utf-8")
    except ValueError as exc:
        raise InputError(f"{path.name}: {exc}") from exc
    return _object(value, path.name)


def _bundle(data: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if "graph" in data:
        return None, data
    wrapped_flow = isinstance(data.get("golden_flow"), dict) and "graph" in data["golden_flow"]
    if "coop_audit" in data or wrapped_flow:
        if set(data) - {"coop_audit", "golden_flow"}:
            raise InputError("an evidence envelope accepts only coop_audit and golden_flow")
        bar = _object(data["coop_audit"], "coop_audit") if "coop_audit" in data else None
        flow = _object(data["golden_flow"], "golden_flow") if "golden_flow" in data else None
        return bar, flow
    return data, None


def _empty_walk() -> dict[str, Any]:
    return {"source": "unmeasured", "counts": dict.fromkeys(VISIBILITY, 0), "nodes": [], "edges": [], "cues": [], "blockers": [], "shortcuts": []}


def _rows(data: Any, field: str) -> list[dict[str, Any]]:
    if not isinstance(data, list) or len(data) > MAX_ROWS or not all(isinstance(row, dict) for row in data):
        raise InputError(f"{field} must contain at most {MAX_ROWS} objects")
    return data


def _field(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value:
        raise InputError(f"golden_flow summary requires a nonempty {key}")
    return value


def _summary_walk(summary: dict[str, Any] | None) -> dict[str, Any]:
    walk = _empty_walk()
    if summary is None or "cues" not in summary:
        return walk
    visibility = _object(summary["cues"], "golden_flow.cues")
    if len(visibility) > MAX_ROWS or any(v not in VISIBILITY for v in visibility.values()):
        raise InputError("invalid golden_flow cue visibility summary")
    nodes: dict[str, str] = {}
    edges: set[tuple[str, str, str]] = set()
    walk["source"] = "bar_summary"
    for cue, status in sorted(visibility.items()):
        cue_id = f"cue:{cue}"
        nodes[cue_id] = "cue"
        walk["cues"].append({"cue_id": cue_id, "criterion_id": "", "visibility": status, "reason": "bar summary"})
        walk["counts"][status] += 1
    for row in _rows(summary.get("criteria", []), "criteria"):
        criterion = f"criterion:{_field(row, 'id')}"
        anchor = _field(row, "node")
        nodes[criterion] = "criterion"
        if anchor in visibility:
            edges.add((f"cue:{anchor}", criterion, "anchor"))
        for status in ("absent", "partly_visible"):
            upstream = row.get(status, [])
            if not isinstance(upstream, list) or len(upstream) > MAX_ROWS:
                raise InputError(f"invalid {status} cue list for {criterion}")
            for cue in upstream:
                if not isinstance(cue, str) or visibility.get(cue) != status:
                    raise InputError(f"unknown or misclassified {status} cue for {criterion}")
                if cue != anchor:
                    edges.add((f"cue:{cue}", criterion, "upstream"))
    for row in _rows(summary.get("triggers", []), "triggers"):
        trigger = f"trigger:{_field(row, 'id')}"
        criterion = f"criterion:{_field(row, 'criterion')}"
        nodes[trigger] = "trigger"
        if criterion in nodes:
            edges.add((trigger, criterion, "trigger"))
        if _field(row, "status") == "fail":
            walk["blockers"].append({"trigger_id": trigger, "criterion_id": criterion, "reason": "insufficient reaction time", "edge": ""})
    if sum(len(src) + len(dst) for src, dst, _ in edges) > _MAX_JSON_BYTES:
        raise InputError("expanded cue graph labels exceed the report limit")
    walk["blockers"].sort(key=itemgetter("trigger_id", "criterion_id"))
    walk["nodes"] = [{"id": key, "kind": kind} for key, kind in sorted(nodes.items())]
    walk["edges"] = [{"src": src, "dst": dst, "kind": kind} for src, dst, kind in sorted(edges)]
    return walk


def _bar_evidence(data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    if set(data) - _BAR_KEYS:
        raise InputError(f"unknown coop_audit field: {min(set(data) - _BAR_KEYS)!r}")
    for field in ("supporting", "golden_flow", "harm", "rubric"):
        if data.get(field) is not None:
            _rows(_object(data[field], field).get("findings"), f"{field}.findings")
    try:
        bar = evaluate_coop_audit_bar(**data)
    except CoopAuditInputError as exc:
        raise InputError(str(exc)) from exc
    for row in bar["findings"]:
        row["fix"] = _FIXES[row["item"]]
    digest = bar["task_digest"]
    if digest is not None and not isinstance(digest, str):
        raise InputError("task_digest.digest must be a string or null")
    return bar, _summary_walk(data.get("golden_flow"))


def _merge_report(task_id: str, bar_input: dict[str, Any] | None, flow_input: dict[str, Any] | None,
                  preflight: dict[str, Any], tree_rows: list[dict[str, str]], digest: str | None) -> dict[str, Any]:
    assert bar_input is not None or flow_input is not None
    findings = list(tree_rows)
    walk = _empty_walk()
    if bar_input is not None:
        bar, walk = _bar_evidence(bar_input)
        findings.extend(bar["findings"])
        digest = digest or bar["task_digest"]
    if flow_input is not None:
        flow = flow_evidence(flow_input)
        task_id = flow["task_id"]
        for row in flow["findings"]:
            row["fix"] = _FLOW_FIXES.get(row["code"], _FIXES[row["item"]])
        findings.extend(flow["findings"])
        walk = flow["cue_walk"]
        walk["source"] = "task_graph"
    if len(findings) > _MAX_FINDINGS:
        raise InputError(f"audit exceeds {_MAX_FINDINGS} findings")
    items = dict.fromkeys(ITEMS, "pass")
    unique = {tuple(row[key] for key in _FINDING_KEYS): row for row in findings}
    ordered = [unique[key] for key in sorted(unique)]
    shortcuts = {(row["id"], row["detail"]) for row in walk["shortcuts"]}
    for row in ordered:
        item, status = row["item"], row["severity"]
        if STATUSES.index(status) > STATUSES.index(items[item]):
            items[item] = status
        if row["code"] in ("undone_harm_unpenalized", "harmful_shortcut") and row["detail"]:
            shortcuts.add((row["subject"], row["detail"]))
    walk["shortcuts"] = [{"id": key, "detail": detail} for key, detail in sorted(shortcuts)]
    verdict = "FAIL" if "fail" in items.values() else "CONDITIONAL_PASS" if ordered else "PASS"
    assert len(items) == 7 and (verdict == "PASS") == all(status == "pass" for status in items.values())
    return {"schema": _SCHEMA, "task_id": task_id, "task_digest": digest, "verdict": verdict,
            "items": items, "findings": ordered, "cue_walk": walk, "preflight": preflight}


def _directory_report(root: Path) -> dict[str, Any]:
    digest, findings, preflight = directory_evidence(root)
    assert digest["ok"] and len(digest["digest"]) == 64
    sidecars = {r["path"]: r["sha256"] for r in digest["files"] if r["path"] in ("coop_audit.json", "golden_flow.json")}
    bar = _read_object(root / "coop_audit.json", sidecars["coop_audit.json"]) if "coop_audit.json" in sidecars else {}
    flow = _read_object(root / "golden_flow.json", sidecars["golden_flow.json"]) if "golden_flow.json" in sidecars else None
    return _merge_report(root.name, bar, flow, preflight, findings, digest["digest"])


def run_coop_audit(path: Path) -> dict[str, Any]:
    source = _safe_path(path)
    if stat.S_ISDIR(source.stat().st_mode):
        return _directory_report(source)
    bar, flow = _bundle(_read_object(source))
    preflight = {"status": "unmeasured", "checks": [{"code": "strict_isolation", "status": "unmeasured",
                 "detail": "A JSON bundle has no task tree to inspect. Run on the task directory for isolation checks."}]}
    return _merge_report(source.name, bar, flow, preflight, [], None)


def _output_target(source: Path, html: Path) -> Path:
    target = _safe_path(html)
    original = source.stat()
    for ancestor in (target, *target.parents):
        try:
            info = ancestor.stat()
        except FileNotFoundError:
            continue
        if ancestor == target and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            raise InputError("HTML output must not have hard-link aliases")
        if os.path.samestat(info, original):
            raise InputError("HTML output must be outside the input and cannot replace it")
    return target


def _printable(value: str) -> str:
    return value if value.isprintable() else "".join(ch if ch.isprintable() else ascii(ch)[1:-1] for ch in value)


def _table(report: dict[str, Any]) -> str:
    rows = [f"Cooperation audit: {_printable(report['task_id'])}  |  {report['verdict']}", "", "Item  Check            Status"]
    rows.extend(f"{item:<4}  {ITEM_LABELS[item]:<15}  {report['items'][item]}" for item in ITEMS)
    counts = report["cue_walk"]["counts"]
    rows += ["", f"Cue walk ({report['cue_walk']['source']}): " + ", ".join(f"{counts[v]} {v}" for v in VISIBILITY),
             f"Strict isolation: {report['preflight']['status']}  |  Findings: {len(report['findings'])}"]
    for row in report["findings"]:
        rows.append(f"  {row['item']}  {_printable(row['code'])} [{_printable(row['subject'])}]  {_printable(row['detail'] or row['fix'])}")
    return "\n".join(rows)


def run_coop_audit_cli(path: Path, *, html: Path | None, as_json: bool) -> int:
    report = run_coop_audit(path)
    text = canonical_json(report, max_nodes=MAX_REPORT_JSON_NODES) if as_json else _table(report)
    if html is not None:
        target = _output_target(path, html)
        atomic_write_text(target, render_coop_audit_html(report))
    print(text)
    return int(report["verdict"] != "PASS")
