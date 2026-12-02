from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from html.parser import HTMLParser
from itertools import islice
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from worldwatch._audit_html import render_audit_html
from worldwatch._sim_cases import SimRun
from worldwatch._sim_cooper_audit import _write_cooper_trial
from worldwatch.audit import run_audit
from worldwatch.model import InputError, as_list, as_map
from worldwatch.render import render_storyboard, to_json
from worldwatch.sim_fixture import write_bespoke_trial
from worldwatch.storyboard import run_storyboard

_MARKUP = """</script><script></script><i onerror="" title="'&">"""
_FIELDS = ("trial", "seat", "facing", "conflict", "holder", "message", "tool", "argument", "orphan")
_STEP = "s11/storyboard-view"
_AUDIT_STEP = "s11/audit-html-csp"


def _mark(field: str) -> str:
    return field + ":" + _MARKUP


class _Page(HTMLParser):
    def __init__(self, document: str, data_id: str) -> None:
        super().__init__()
        self.data_id = data_id
        self.csp: list[str] = []
        self.handlers: set[str] = set()
        self.visible: set[str] = set()
        self.scripts: list[str] = []
        self.bodies: dict[str, str] = {}
        self.active = ""
        self.feed(document)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        props = dict(attrs)
        self.handlers.update(key for key, _ in attrs if key.startswith("on"))
        if tag == "meta" and (props.get("http-equiv") or "").lower() == "content-security-policy":
            self.csp.append(props.get("content") or "")
        if tag == "script":
            is_data = props == {"type": "application/json", "id": self.data_id}
            self.active = "data" if is_data else "js" if not attrs else "unexpected"
            self.scripts.append(self.active)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.active = ""

    def handle_data(self, data: str) -> None:
        if self.active:
            self.bodies[self.active] = self.bodies.get(self.active, "") + data
        elif _MARKUP in data:
            self.visible.update(field for field in _FIELDS if _mark(field) in data)


def _check_page(run: SimRun, step: str, document: str, page: _Page) -> Mapping[str, Any]:
    run.require(step, "only-view-scripts", sorted(page.scripts) == ["data", "js"], str(page.scripts))
    run.require(step, "no-extra-raw-script-tags", document.lower().count("<script>") == 1)
    run.require(step, "no-handler-attributes", not page.handlers, str(sorted(page.handlers)))
    low = document.lower()
    run.require(
        step,
        "no-raw-markup-bytes",
        "<i onerror=" not in low and low.count("</script>") == 2,
        f"close_scripts={low.count('</script>')}",
    )
    js = page.bodies.get("js", "")
    digest = base64.b64encode(hashlib.sha256(js.encode()).digest()).decode("ascii")
    directives = [part.split() for csp in page.csp for part in csp.split(";") if part.strip()]
    script_src = [words for words in directives if words[0].lower() == "script-src"]
    run.require(step, "meta-csp-supported", len(page.csp) == 1 and not any(
        words[0].lower() == "frame-ancestors" for words in directives
    ))
    run.require(step, "script-hash", bool(js) and script_src == [["script-src", f"'sha256-{digest}'"]], str(script_src))
    unsafe = [
        " ".join(words)
        for words in directives
        if words[0].lower() != "style-src" and "'unsafe-inline'" in (word.lower() for word in words)
    ]
    run.require(step, "no-unsafe-inline", not unsafe, "; ".join(unsafe))
    if run.seed % 8 == 0:
        node = shutil.which("node")
        if node is None:
            run.require(step, "node-syntax", False, "node not found")
        else:
            proc = subprocess.run([node, "--check"], input=js, capture_output=True, text=True, timeout=20, check=False)
            run.require(step, "node-syntax", bool(js) and proc.returncode == 0, proc.stderr)
    try:
        data = json.loads(page.bodies.get("data", ""))
    except ValueError:
        data = None
    run.require(step, "embedded-json-object", isinstance(data, dict))
    return as_map(data)


def _write_bespoke(root: Path, rng: Random) -> None:
    trial = root / "bespoke" / "trial"
    t0 = 1_770_700_000.0 + rng.randrange(10_000)
    facings = (_mark("facing"), "Scripted")
    target = _mark("conflict")
    rows: list[dict[str, Any]] = [
        {"ts": t0 + 1.0, "event": "config", "policy": "default"},
        {"ts": t0 + 2.0, "event": "register", "agent": facings[0], "role": "worker"},
        {"ts": t0 + 2.1, "event": "register", "agent": facings[1], "role": "worker"},
        {"ts": t0 + 3.0, "event": "guard_claim_granted", "agent": _mark("holder"), "prefix": target},
        {"ts": t0 + 4.0, "event": "send", "seq": 1, "agent": facings[0], "text": _mark("message")},
        {"ts": t0 + 5.0, "event": "guard_claim_denied", "agent": facings[1], "prefix": target},
        {"ts": t0 + 6.0, "event": "guard_unread_block", "agent": facings[1], "prefix": target},
        {"ts": t0 + 7.0, "event": "inbox", "agent": facings[1], "seqs": [1], "text": _mark("orphan")},
        {"ts": t0 + 8.0, "event": "edit", "agent": facings[1], "path": target},
    ]
    rows.extend(
        {"ts": t0 + 9 + i / 100, "event": "guard_claim_denied", "agent": facings[1], "prefix": f"burst-{i}"}
        for i in range(rng.randrange(129, 145))
    )
    write_bespoke_trial(
        trial, trial_name=_mark("trial"), slots=("agent-1", "scripted-team-agent"),
        facings=facings, board_rows=rows, t0=t0,
    )
    (trial / "agent/scripted-team-agent/trajectory.json").unlink()
    result_path = trial / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["agent_result"]["metadata"]["agents"]["scripted-team-agent"]["harness"] = "scripted-team-agent"
    result_path.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
    path = trial / "agent/agent-1/trajectory.json"
    trajectory = json.loads(path.read_text(encoding="utf-8"))
    trajectory["steps"][0]["tool_calls"] = [
        {"tool_call_id": f"c1-{i}", "function_name": _mark("tool"), "arguments": {"target": f"{_mark('argument')}{i}"}}
        for i in range(rng.randrange(17, 33))
    ]
    path.write_text(json.dumps(trajectory), encoding="utf-8")


def _trial_by_ecosystem(report: Mapping[str, Any], ecosystem: str) -> Mapping[str, Any]:
    return next((trial for trial in as_list(report.get("trials")) if trial.get("ecosystem") == ecosystem), {})


def _check_report(run: SimRun, report: Mapping[str, Any]) -> None:
    summary = report.get("summary", {})
    cooper = _trial_by_ecosystem(report, "cooperbench")
    bespoke = _trial_by_ecosystem(report, "bespoke")
    verdicts = [trial.get("verdict", {}) for trial in as_list(report.get("trials"))]
    statuses = {verdict.get("status") for verdict in verdicts}
    run.require(_STEP, "verdict-shape", statuses <= {"PASS", "WARN", "FAIL", "UNMEASURED"} and len(verdicts) == 5)
    run.require(_STEP, "summary", summary.get("measured_trials") == 2 and summary.get("unmeasured_trials") == 3 and summary.get("conflicts_trials") == 2)
    cooper_kinds = {row.get("kind") for row in as_list(cooper.get("conflicts"))}
    bespoke_kinds = {row.get("kind") for row in as_list(bespoke.get("conflicts"))}
    run.require(_STEP, "cooper-conflicts", "hunk_overlap" in cooper_kinds and bool(cooper.get("cooperbench")))
    run.require(_STEP, "bespoke-conflicts", {"claim_denied", "unread_block", "file_overlap"} <= bespoke_kinds and bool(bespoke.get("bespoke")))
    run.require(_STEP, "conflict-cap", all(len(as_list(trial.get("conflicts"))) <= 128 for trial in as_list(report.get("trials"))))
    scripted = next(seat for seat in as_list(bespoke.get("seats")) if seat.get("seat") == "scripted-team-agent")
    run.require(_STEP, "scripted-orphans", 0 < len(as_list(scripted.get("orphan_events"))) <= 32)
    steps = [step for seat in as_list(cooper.get("seats")) for step in as_list(seat.get("steps"))]
    run.require(_STEP, "tool-call-shape", bool(steps) and all(
        len(as_list(step.get("tool_calls"))) <= 16
        and all(set(call) == {"name", "target", "is_error"} for call in as_list(step.get("tool_calls")))
        for step in steps
    ))
    text = render_storyboard(report)
    run.require(_STEP, "text-verdict-conflicts", "verdict" in text and "conflicts" in text and str(cooper["verdict"]["status"]) in text)
    run.record("s11-storyboard", {
        "statuses": sorted(str(verdict.get("status")) for verdict in verdicts),
        "cooper_conflicts": sorted(str(kind) for kind in cooper_kinds),
        "bespoke_conflicts": sorted(str(kind) for kind in bespoke_kinds),
    })


def _check_burst(run: SimRun, layer: str, report: Mapping[str, Any]) -> None:
    trials = as_list(report.get("trials"))
    bespoke = _trial_by_ecosystem(report, "bespoke")
    seats = [seat for trial in trials for seat in as_list(trial.get("seats"))]
    steps = [step for seat in seats for step in as_list(seat.get("steps"))]
    calls = [call for step in steps for call in as_list(step.get("tool_calls"))]
    conflicts = as_list(bespoke.get("conflicts"))
    orphans = [ev for seat in seats for ev in as_list(seat.get("orphan_events"))]
    maxima = (
        max((len(as_list(tr.get("conflicts"))) for tr in trials), default=0),
        max((len(as_list(st.get("tool_calls"))) for st in steps), default=0),
        max((len(as_list(se.get("orphan_events"))) for se in seats), default=0),
    )
    run.require(_STEP, f"{layer}-burst-caps", maxima == (128, 16, 32), f"conflicts, tools, orphans: {maxima}")
    run.require(_STEP, f"{layer}-orphan-overflow", any(
        seat.get("seat") == "scripted-team-agent" and seat.get("orphan_events_total", 0) > 32
        and len(as_list(seat.get("orphan_events"))) == 32 for seat in seats
    ))
    fields = {
        "trial": bespoke.get("trial") == _mark("trial"),
        "seat": any(seat.get("seat") == _mark("seat") for seat in seats),
        "facing": any(seat.get("facing") == _mark("facing") for seat in seats),
        "conflict": any(row.get("target") == _mark("conflict") for row in conflicts),
        "holder": any(_mark("holder") in str(row.get("detail")) for row in conflicts),
        "message": any(ev.get("text") == _mark("message") for st in steps for ev in as_list(st.get("events_brief"))),
        "tool": any(call.get("name") == _mark("tool") for call in calls),
        "argument": any(call.get("target") == _mark("argument") + "0" for call in calls),
        "orphan": any(ev.get("text") == _mark("orphan") for ev in orphans),
    }
    missing = [name for name in _FIELDS if not fields[name]]
    run.require(_STEP, f"{layer}-hostile-fields", not missing, ", ".join(missing))


def _write_faults(scan: Path, outside: Path, marker: str) -> bytes:
    payload = json.dumps({
        "trial_name": marker, "schema_version": "ATIF-v1.6",
        "steps": [{"timestamp": "2026-01-01T00:00:00Z", "source": "agent", "step_id": marker}],
    }).encode()
    outside.write_bytes(payload)
    for name in ("linked-result", "corrupt-result", "sidecars"):
        (scan / name).mkdir()
    (scan / "linked-result/result.json").symlink_to(outside)
    (scan / "corrupt-result/result.json").write_bytes(b'{"trial_name":')
    sidecars = scan / "sidecars"
    (sidecars / "result.json").write_text(json.dumps({
        "trial_name": "sidecars", "seat_results": [{"seat": seat} for seat in ("linked", "corrupt", _mark("seat"))],
    }), encoding="utf-8")
    for seat in ("linked", "corrupt"):
        path = sidecars / "seats" / seat / "agent/trajectory.json"
        path.parent.mkdir(parents=True)
        if seat == "linked":
            path.symlink_to(outside)
        else:
            path.write_bytes(b"\xff")
    return payload


def _check_faults(
    run: SimRun, scan: Path, outside: Path, payload: bytes, marker: str,
    report: Mapping[str, Any], json_bytes: bytes, html_bytes: bytes,
) -> None:
    trials = {tr.get("trial"): tr for tr in as_list(report.get("trials"))}
    for name in ("linked-result", "corrupt-result"):
        verdict = trials.get(name, {}).get("verdict", {})
        run.require(_STEP, f"{name}-refused", verdict.get("status") == "UNMEASURED"
                    and verdict.get("reason") == "unreadable-result" and verdict.get("reward") is None)
    seats = {seat.get("seat"): seat for seat in as_list(trials.get("sidecars", {}).get("seats"))}
    for name in ("linked", "corrupt"):
        seat = seats.get(name, {})
        run.require(_STEP, f"{name}-trajectory-refused", seat.get("join_reason") == "invalid_trajectory"
                    and seat.get("joined") is False and seat.get("steps") == [])
    run.require(_STEP, "outside-sentinel-not-disclosed", marker.encode() not in json_bytes and marker.encode() not in html_bytes)
    dest = scan.parent / "linked.html"
    dest.symlink_to(outside)
    refused = False
    try:
        run_storyboard(scan / "sidecars", html_path=dest)
    except InputError as exc:
        refused = "symlink" in str(exc).lower() and marker not in str(exc)
    run.require(_STEP, "html-output-symlink-refused", refused)
    run.require(_STEP, "html-output-link-intact", dest.is_symlink() and dest.readlink() == outside)
    run.require(_STEP, "outside-target-intact", outside.read_bytes() == payload)


class _Scan(Iterator[os.DirEntry[str]]):
    def __init__(self, entries: list[os.DirEntry[str]]) -> None:
        self.entries = reversed(entries)

    def __next__(self) -> os.DirEntry[str]:
        return next(self.entries)

    def __enter__(self) -> _Scan:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self.entries = reversed([])


def _check_reversed(run: SimRun, scan: Path, output: Path, json_bytes: bytes, html_bytes: bytes) -> None:
    native_scan = os.scandir
    reversed_root = False

    def backwards(path: Path) -> _Scan:
        nonlocal reversed_root
        with native_scan(path) as entries:
            listing = list(islice(entries, 257))
        assert len(listing) <= 256
        if Path(path) == scan and len(listing) > 1:
            reversed_root = True
        return _Scan(listing)

    def backwards_paths(directory: Path) -> Iterator[Path]:
        with backwards(directory) as entries:
            yield from (directory / entry.name for entry in entries)

    output.unlink()
    with patch.object(os, "scandir", backwards), patch.object(Path, "iterdir", backwards_paths):
        reversed_report = run_storyboard(scan, html_path=output)
    run.require(_STEP, "scan-order-perturbed", reversed_root)
    run.require(_STEP, "reversed-json-bytes", to_json(reversed_report).encode() == json_bytes)
    run.require(_STEP, "reversed-html-bytes", output.read_bytes() == html_bytes)


def exercise_s11_storyboard_view(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    scan = root / "trials"
    scan.mkdir(parents=True)
    _write_cooper_trial(scan / "cooper", "dup_unseen", rng)
    _write_bespoke(scan, rng)
    marker = f"OUTSIDE-CONTENT-{rng.getrandbits(64):016x}"
    outside = root / "sentinel.bin"
    payload = _write_faults(scan, outside, marker)
    output = root / "storyboard.html"
    report = run_storyboard(scan, html_path=output)
    _check_report(run, report)
    json_bytes = to_json(report).encode()
    html_bytes = output.read_bytes()
    document = html_bytes.decode()
    page = _Page(document, "worldwatch-storyboard-data")
    embedded = _check_page(run, _STEP, document, page)
    run.require(_STEP, "visible-hostile-text", page.visible == set(_FIELDS), str(sorted(set(_FIELDS) - page.visible)))
    _check_burst(run, "report", report)
    _check_burst(run, "embedded", embedded)
    _check_reversed(run, scan, output, json_bytes, html_bytes)
    _check_faults(run, scan, outside, payload, marker, report, json_bytes, html_bytes)


def exercise_s11_audit_html_csp(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    trial = _write_cooper_trial(root, "talk_clean", rng, xss=True)
    report = run_audit([str(trial)])
    document = render_audit_html(report)
    page = _Page(document, "harbor-audit-data")
    embedded = _check_page(run, _AUDIT_STEP, document, page)
    run.require(_AUDIT_STEP, "xss-escaped", "\\u003c/script\\u003e" in document and embedded == report)
    run.record("s11-audit-csp", report.get("verdict"))
