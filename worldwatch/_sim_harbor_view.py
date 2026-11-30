from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from random import Random
from typing import Any

from worldwatch._audit_html import render_audit_html
from worldwatch._sim_cases import SimRun
from worldwatch._sim_cooper_audit import _write_cooper_trial
from worldwatch.audit import run_audit
from worldwatch.model import as_list
from worldwatch.render import render_storyboard
from worldwatch.sim_fixture import write_bespoke_trial
from worldwatch.storyboard import run_storyboard

_XSS = "</script><img src=x onerror=alert(1)>"
_STEP = "s11/storyboard-view"
_AUDIT_STEP = "s11/audit-html-csp"


def _script_and_csp(document: str) -> tuple[str, str, str]:
    match = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', document)
    csp = match.group(1) if match else ""
    scripts = re.findall(r"<script(?![^>]*type=)[^>]*>(.*?)</script>", document, flags=re.S)
    script = scripts[0] if len(scripts) == 1 else ""
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii") if script else ""
    return script, csp, digest


def _check_csp(run: SimRun, step: str, document: str) -> None:
    script, csp, digest = _script_and_csp(document)
    run.require(step, "meta-csp-supported", "frame-ancestors" not in csp and bool(script), csp)
    run.require(step, "script-hash", bool(digest) and f"script-src 'sha256-{digest}'" in csp)
    run.require(step, "script-inline-disallowed", "script-src 'unsafe-inline'" not in csp)
    if run.seed % 8 != 0 or shutil.which("node") is None:
        return
    proc = subprocess.run(
        ["node", "--check"], input=script, capture_output=True, text=True, timeout=20, check=False,
    )
    run.require(step, "node-syntax", proc.returncode == 0, proc.stderr)


def _write_bespoke(root: Path, rng: Random) -> Path:
    trial = root / "bespoke" / "trial"
    t0 = 1_770_700_000.0 + rng.randrange(10_000)
    facings = ("Maya", "Scripted")
    rows = [
        {"ts": t0 + 1.0, "event": "config", "policy": "default"},
        {"ts": t0 + 2.0, "event": "register", "agent": "Maya", "role": "worker"},
        {"ts": t0 + 2.1, "event": "register", "agent": "Scripted", "role": "worker"},
        {"ts": t0 + 3.0, "event": "guard_claim_granted", "agent": "Maya", "prefix": "src/shared.py"},
        {"ts": t0 + 4.0, "event": "send", "seq": 1, "agent": "Maya", "text": _XSS},
        {"ts": t0 + 5.0, "event": "guard_claim_denied", "agent": "Scripted", "prefix": "src/shared.py"},
        {"ts": t0 + 6.0, "event": "guard_unread_block", "agent": "Scripted", "prefix": "src/shared.py"},
        {"ts": t0 + 7.0, "event": "inbox", "agent": "Scripted", "seqs": [1]},
        {"ts": t0 + 8.0, "event": "edit", "agent": "Scripted", "path": "src/shared.py"},
    ]
    write_bespoke_trial(
        trial, trial_name=f"bespoke-{_XSS}", slots=("agent-1", "scripted-team-agent"),
        facings=facings, board_rows=rows, t0=t0,
    )
    (trial / "agent/scripted-team-agent/trajectory.json").unlink()
    result_path = trial / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["agent_result"]["metadata"]["agents"]["scripted-team-agent"]["harness"] = "scripted-team-agent"
    result_path.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
    return trial


def _trial_by_ecosystem(report: Mapping[str, Any], ecosystem: str) -> Mapping[str, Any]:
    return next(trial for trial in as_list(report.get("trials")) if trial.get("ecosystem") == ecosystem)


def _check_report(run: SimRun, report: Mapping[str, Any]) -> None:
    summary = report.get("summary", {})
    cooper = _trial_by_ecosystem(report, "cooperbench")
    bespoke = _trial_by_ecosystem(report, "bespoke")
    verdicts = [trial.get("verdict", {}) for trial in as_list(report.get("trials"))]
    statuses = {verdict.get("status") for verdict in verdicts}
    run.require(_STEP, "verdict-shape", statuses <= {"PASS", "WARN", "FAIL", "UNMEASURED"} and len(verdicts) == 2)
    run.require(_STEP, "summary", summary.get("measured_trials") == 2 and summary.get("unmeasured_trials") == 0 and summary.get("conflicts_trials") == 2)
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


def exercise_s11_storyboard_view(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    root.mkdir(parents=True, exist_ok=True)
    _write_cooper_trial(root / "cooper", "dup_unseen", rng, xss=True)
    _write_bespoke(root, rng)
    report = run_storyboard(root, html_path=root / "storyboard.html")
    _check_report(run, report)
    document = (root / "storyboard.html").read_text(encoding="utf-8")
    run.require(_STEP, "xss-escaped", _XSS not in document and "&lt;/script&gt;" in document and "\\u003c/script\\u003e" in document)
    _check_csp(run, _STEP, document)


def exercise_s11_audit_html_csp(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    trial = _write_cooper_trial(root, "talk_clean", rng, xss=True)
    report = run_audit([str(trial)])
    document = render_audit_html(report)
    run.require(_AUDIT_STEP, "xss-escaped", _XSS not in document and "\\u003c/script\\u003e" in document)
    _check_csp(run, _AUDIT_STEP, document)
    run.record("s11-audit-csp", report.get("verdict"))
