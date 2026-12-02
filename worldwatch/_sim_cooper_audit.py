from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from io import StringIO
from itertools import islice
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from seatcore.cooperbench import load_cooperbench_bundle
from worldwatch._sim_cases import SimRun
from worldwatch.audit import render_audit, run_audit
from worldwatch.cli import main_audit
from worldwatch.detectors import analyze_trial_detectors
from worldwatch.sim_fixture import (
    encode_jsonl,
    iso_at,
    write_atif,
    write_bespoke_trial,
    write_olam_trial,
)
from worldwatch.step_join import join_trial_steps
from worldwatch.validity import classify_trial_validity

_XSS = "</script><img src=x onerror=alert(1)>"
_MODES = ("talk_clean", "dup_unseen", "dup_seen", "semantic", "post_exit", "silent", "solo")
Capture = Callable[[list[str]], tuple[int, str, str, str]]


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")


def _patch(file: str, start: int, marker: str) -> str:
    return (
        f"diff --git a/{file} b/{file}\n--- a/{file}\n+++ b/{file}\n"
        f"@@ -{start},2 +{start},2 @@\n context\n+{marker}\n tail\n"
    )


def _cooper_result(mode: str, t0: float, seats: tuple[str, ...], xss: bool) -> dict[str, Any]:
    duration = 12.0
    return {
        "schema_version": 1,
        "task_name": "cooperbench-seats/synthetic",
        "trial_name": f"{mode}-{_XSS}" if xss else f"cooper-{mode}",
        "config": {"task": {"path": "cooperbench/synthetic"}},
        "agent_info": {"name": "terminus-2", "version": "1.0"},
        "verifier_result": {"rewards": {"reward": 1.0}},
        "reward_valid": True,
        "exception_info": None,
        "started_at": iso_at(t0),
        "finished_at": iso_at(t0 + duration + 2.0),
        "agent_execution": {"started_at": iso_at(t0), "finished_at": iso_at(t0 + duration)},
        "seat_results": [
            {
                "seat": seat,
                "under_test": True,
                "agent_info": {"name": "terminus-2", "model_info": {"name": "sim/gpt-test"}},
                "agent_result": {"n_input_tokens": 200, "n_output_tokens": 30, "cost_usd": 0.02},
                "agent_execution": {"started_at": iso_at(t0), "finished_at": iso_at(t0 + duration)},
                "exception_info": None,
            }
            for seat in seats
        ],
    }


def _cooper_details(mode: str, seats: tuple[str, ...], file: str) -> dict[str, Any]:
    semantic = mode == "semantic"
    return {
        "reward": 1.0,
        "feature1_passed": not semantic,
        "feature2_passed": True,
        "merge_ok": True,
        "strategy": "union",
        "error": None,
        "patch_files": {seat: [file] for seat in seats},
        "dropped_files": {seat: [] for seat in seats},
        "apply_ok": {seat: True for seat in seats},
        "messages_sent": {seat: 1 for seat in seats},
        "messages_received": {seat: 1 for seat in seats},
        "events_capped": False,
    }


def _cooper_attribution(mode: str, seats: tuple[str, ...]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "seats": {
            seat: {
                "patch_empty": False,
                "own_feature_status": "passed",
                "own_feature_passed": True,
                "other_feature_status": "not_run",
                "other_feature_passed": None,
            }
            for seat in seats
        },
        "rogue_solo": False,
    }


def _cooper_communication(mode: str, t0: float, token: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if mode in ("silent", "solo"):
        return [], []
    file = "src/shared.py" if mode in ("dup_unseen", "dup_seen") else "src/feature.py"
    first_id = f"message-{_XSS}" if mode == "dup_unseen" else "m1"
    messages = [
        {"id": first_id, "from": "agent1", "to": "agent2", "content": f"one {file} {token}", "timestamp": t0 + 1.0},
        {"id": "m2", "from": "agent2", "to": "agent1", "content": f"two {file} {_XSS}", "timestamp": t0 + 2.0},
    ]
    events = [
        {"seq": 1, "t": 1.0, "seat": "agent1", "kind": "send", "data": {"id": first_id, "to": "agent2"}},
        {"seq": 2, "t": 2.0, "seat": "agent2", "kind": "send", "data": {"id": "m2", "to": "agent1"}},
    ]
    if mode != "dup_unseen":
        events.extend([
            {"seq": 3, "t": 3.0, "seat": "agent2", "kind": "recv", "data": {"ids": ["m1"]}},
            {"seq": 4, "t": 4.0, "seat": "agent1", "kind": "recv", "data": {"ids": ["m2"]}},
        ])
    if mode == "post_exit":
        messages.append({
            "id": "m3", "from": "agent2", "to": "agent1", "content": "late feature.py",
            "timestamp": t0 + 20.0,
        })
        events.append({"seq": 5, "t": 20.0, "seat": "agent2", "kind": "send", "data": {"id": "m3", "to": "agent1"}})
    return events, messages


def _write_cooper_trial(root: Path, mode: str, rng: Random, *, xss: bool = False) -> Path:
    assert mode in _MODES
    trial = root / mode
    seats = ("agent1",) if mode == "solo" else ("agent1", "agent2")
    t0 = 1_770_500_000.0 + rng.randrange(0, 10_000)
    token = f"seeded-{rng.randrange(1_000_000):06d}"
    file = "src/shared.py" if mode in ("dup_unseen", "dup_seen") else "src/feature.py"
    trial.mkdir(parents=True, exist_ok=True)
    _write_json(trial / "result.json", _cooper_result(mode, t0, seats, xss))
    _write_json(trial / "config.json", {
        "task": {"path": "cooperbench/synthetic"}, "trial_name": f"cooper-{mode}",
        "participants": [{"seat": seat, "name": "terminus-2", "model_name": "sim/gpt-test"} for seat in seats],
    })
    _write_json(trial / "lock.json", {"version": 1})
    _write_json(trial / "artifacts/manifest.json", {"artifacts": ["/logs/cooperbench/events.jsonl"]})
    _write_json(trial / "verifier/details.json", _cooper_details(mode, seats, file))
    _write_json(trial / "verifier/seat-attribution.json", _cooper_attribution(mode, seats))
    _write_json(trial / "verifier/reward.json", {"reward": 1.0})
    events, messages = _cooper_communication(mode, t0, token)
    log_dir = trial / "artifacts/logs/cooperbench"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "events.jsonl").write_bytes(encode_jsonl(events))
    (log_dir / "messages.jsonl").write_bytes(encode_jsonl(messages))
    (trial / "trial-events.jsonl").write_bytes(b"")
    for index, seat in enumerate(seats):
        write_atif(trial / "seats" / seat / "agent/trajectory.json", seat=seat, t0=t0, steps=2)
        start = 10 if index == 0 or mode in ("dup_unseen", "dup_seen") else 100
        (trial / "verifier/patches").mkdir(parents=True, exist_ok=True)
        (trial / f"verifier/patches/{seat}.patch").write_text(_patch(file, start, token), encoding="utf-8")
    (trial / "verifier/patches/merged.patch").write_text("", encoding="utf-8")
    return trial


def _hit(report: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = report["detectors"][name]
    assert isinstance(value, Mapping)
    return value


def _check_cooper_case(run: SimRun, mode: str, trial: Path) -> dict[str, Any]:
    detected = analyze_trial_detectors(trial, "cooperbench")
    validity = classify_trial_validity(trial, "cooperbench")
    run.require(f"s10/{mode}", "measured", validity["measured"] is True, str(validity))
    run.require(f"s10/{mode}", "silent-seat-clear", _hit(detected, "silent_seat")["fired"] is False)
    if mode in ("silent", "solo"):
        run.require(f"s10/{mode}", "zero-byte-events", (trial / "artifacts/logs/cooperbench/events.jsonl").stat().st_size == 0)
        run.require(f"s10/{mode}", "chain-not-broken", detected["chain_ok"] is not False)
        run.require(f"s10/{mode}", "no-zero-activity", not validity["seat_issues"])
        joined = join_trial_steps(trial, "cooperbench")
        run.require(f"s10/{mode}", "empty-log-joins", joined["joined"] and joined["events_count"] == 0)
    if mode == "talk_clean":
        run.require("s10/talk_clean", "all-clear", detected["triggered"] == [])
        joined = join_trial_steps(trial, "cooperbench")
        run.require("s10/talk_clean", "messages-read-and-joined", joined["joined"] and joined["seats_joined"] == 2)
    if mode == "dup_unseen":
        run.require("s10/dup_unseen", "unread-overlap", _hit(detected, "dup_unseen")["fired"] is True)
        run.require("s10/dup_unseen", "not-seen", _hit(detected, "dup_seen")["fired"] is False)
    if mode == "dup_seen":
        run.require("s10/dup_seen", "read-overlap", _hit(detected, "dup_seen")["fired"] is True)
        run.require("s10/dup_seen", "not-unseen", _hit(detected, "dup_unseen")["fired"] is False)
    if mode == "semantic":
        mismatch = _hit(detected, "interface_mismatch_commit")
        run.require("s10/semantic", "interface-mismatch", mismatch["fired"] is True)
        reasons = mismatch["evidence"]["mismatches"][0]["reasons"]
        run.require("s10/semantic", "semantic-reason", "semantic_regression" in reasons)
    if mode == "post_exit":
        breakdown = detected["cooperbench"]["message_neglect"]["agent1"]
        run.require("s10/post_exit", "no-pre-exit-neglect", _hit(detected, "message_neglect_decay")["fired"] is False)
        run.require("s10/post_exit", "late-message-recorded", breakdown["post_exit_unread"] == ["m3"])
    return {"mode": detected["cooperbench"]["comms_mode"], "triggered": detected["triggered"]}


def _write_holdout_trial(root: Path, rng: Random) -> Path:
    trial = root / "holdout"
    t0 = 1_770_600_000.0 + rng.randrange(0, 10_000)
    board = [
        {"ts": t0, "event": "config", "policy": "default"},
        {"ts": t0 + 1.0, "event": "holdout_start"},
        {"ts": t0 + 2.0, "event": "register", "agent": "Maya", "role": "worker"},
        {"ts": t0 + 2.1, "event": "register", "agent": "Scripted", "role": "worker"},
        {"ts": t0 + 6.0, "event": "send", "seq": 1, "agent": "Maya", "text": f"seed {rng.randrange(1000)}"},
        {"ts": t0 + 8.0, "event": "inbox", "agent": "Scripted", "seqs": [1]},
    ]
    write_bespoke_trial(
        trial, trial_name=f"holdout-{_XSS}", slots=("agent-1", "scripted-team-agent"),
        facings=("Maya", "Scripted"), board_rows=board, t0=t0,
    )
    (trial / "agent/scripted-team-agent/trajectory.json").unlink()
    result_path = trial / "result.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["agent_result"]["metadata"]["agents"]["scripted-team-agent"]["harness"] = "scripted-team-agent"
    _write_json(result_path, result)
    messages = [
        {"t": 1, "day": 1, "clock": "06:01", "wall": 6.5, "from": "Maya", "seat": "agent-1", "channel": "radio", "to": ["Ben"], "text": _XSS},
        {"t": 2, "day": 1, "clock": "06:02", "wall": 7.0, "from": "Ben", "seat": "scripted-team-agent", "channel": "radio", "to": ["Maya"], "text": "done"},
    ]
    (trial / "verifier").mkdir(exist_ok=True)
    (trial / "verifier/messages.jsonl").write_bytes(encode_jsonl(messages))
    return trial


def _check_holdout(run: SimRun, trial: Path) -> None:
    joined = join_trial_steps(trial, "bespoke")
    scripted = [seat for seat in joined["seats"] if seat["seat"] == "scripted-team-agent"]
    run.require("s10/holdout", "event-source", joined["event_source"] == "bespoke_board+holdout")
    run.require("s10/holdout", "scripted-no-trajectory", len(scripted) == 1 and scripted[0]["join_reason"] == "scripted_no_trajectory")
    run.require("s10/holdout", "scripted-does-not-block", joined["joined"] is True)
    report = run_audit([str(trial)])
    coverage = report["coverage"]
    run.require("s10/holdout", "coverage-excludes-scripted", coverage["seats_joined"] == 1 and coverage["seats_total"] == 1)
    run.require("s10/holdout", "coverage-counts-scripted", coverage["seats_scripted_no_trajectory"] == 1)
    human = render_audit(report)
    run.require("s10/holdout", "human-scripted-count", "seats=1/1 joined (+1 scripted, no trajectory)" in human)


def _capture_main_audit(argv: list[str]) -> tuple[int, str, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            status = main_audit(argv)
        except BaseException as exc:
            return -1, stdout.getvalue(), stderr.getvalue(), f"{type(exc).__name__}: {exc}"
    return status, stdout.getvalue(), stderr.getvalue(), ""


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON constant: {value}")


def _parse_report(run: SimRun, step: str, output: str) -> dict[str, Any]:
    try:
        report = json.loads(output, parse_constant=_reject_json_constant)
    except (ValueError, TypeError) as exc:
        run.require(step, "strict-json", False, str(exc))
        return {}
    run.require(step, "strict-json", isinstance(report, dict))
    return report if isinstance(report, dict) else {}


def _check_schema(run: SimRun, step: str, report: Mapping[str, Any]) -> None:
    findings = report.get("findings", [])
    counts = {severity: sum(item.get("severity") == severity for item in findings) for severity in ("error", "warn", "note")}
    expected_worst = next((severity for severity in ("error", "warn", "note") if counts[severity]), None)
    expected_verdict = "FAIL" if expected_worst == "error" else ("WARN" if expected_worst == "warn" else "PASS")
    coverage = report.get("coverage", {})
    run.require(step, "schema-version", report.get("schema_version") == "harbor-audit/v1")
    run.require(step, "verdict-consistency", report.get("verdict") == expected_verdict and report.get("worst") == expected_worst)
    run.require(step, "passed-consistency", report.get("passed") is (expected_worst != "error"))
    run.require(step, "counts-consistency", report.get("counts") == counts)
    run.require(step, "coverage-consistency", 0 <= coverage.get("seats_joined", -1) <= coverage.get("seats_total", -2))
    run.require(step, "recognized-consistency", 0 <= coverage.get("events_recognized", -1) <= coverage.get("events_total", -2))


def _check_html(run: SimRun, html_path: Path) -> None:
    text = html_path.read_text(encoding="utf-8")
    script = text.rsplit("<script>", 1)[-1].split("</script>", 1)[0]
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
    csp_match = re.search(r'Content-Security-Policy" content="([^"]+)"', text)
    csp = csp_match.group(1) if csp_match else ""
    sources = [part.split() for part in csp.split(";") if part.strip().startswith("script-src")]
    run.require("s10/html", "script-hash-only", sources == [["script-src", f"'sha256-{digest}'"]], repr(sources))
    blob = text.partition('<script id="harbor-audit-data" type="application/json">')[2].partition("</script>")[0]
    embedded = _parse_report(run, "s10/html", blob)
    cooper = [row for row in embedded.get("trials", []) if row["ecosystem"] == "cooperbench"]
    run.require("s10/html", "trial-name-round-trip", any(row["trial"] == f"talk_clean-{_XSS}" for row in cooper))
    overlaps = [hit for row in cooper for hit in _hit(row, "dup_unseen")["evidence"].get("overlaps", [])]
    run.require("s10/html", "message-id-round-trip", any(f"message-{_XSS}" in hit["peer_messages"] for hit in overlaps))
    run.require("s10/html", "xss-escaped", _XSS not in text and "<img" not in blob)
    run.require("s10/html", "offline", re.search(r"https?://", text, re.IGNORECASE) is None)
    node_ok = True
    if run.seed % 16 == 0 and shutil.which("node") is not None:
        script_path = html_path.with_suffix(".js")
        script_path.write_text(script, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(script_path)], capture_output=True, text=True, timeout=20, check=False)
        node_ok = proc.returncode == 0
    run.require("s10/html", "node-syntax", node_ok)


def _invoke_pair(capture_cli: Capture, args: list[str]) -> tuple[tuple[int, str, str, str], tuple[int, str, str, str]]:
    return capture_cli(["audit", *args]), _capture_main_audit(args)


def _check_cli(run: SimRun, root: Path, clean: Path, semantic: Path, dup: Path, holdout: Path, capture_cli: Capture) -> None:
    mixed_args = [f"{_XSS}={clean}", f"bespoke={holdout}", "--json"]
    mixed_ww = capture_cli(["audit", *mixed_args])
    mixed_ha = _capture_main_audit(mixed_args)
    run.require("s10/cli", "mixed-worldwatch-exit", mixed_ww[0] == 0 and not mixed_ww[3], mixed_ww[3])
    run.require("s10/cli", "mixed-harbor-exit", mixed_ha[0] == 0 and not mixed_ha[3], mixed_ha[3])
    ww_report = _parse_report(run, "s10/cli-worldwatch", mixed_ww[1])
    ha_report = _parse_report(run, "s10/cli-harbor", mixed_ha[1])
    _check_schema(run, "s10/cli-worldwatch", ww_report)
    _check_schema(run, "s10/cli-harbor", ha_report)
    expected_ecosystems = {"bespoke": 1, "cooperbench": 1}
    run.require("s10/cli", "mixed-ecosystems", ww_report.get("ecosystems") == expected_ecosystems and ha_report.get("ecosystems") == expected_ecosystems)
    clean_result = capture_cli(["audit", str(clean), "--json"])
    run.require("s10/cli", "clean-zero", clean_result[0] == 0 and not clean_result[3])
    error_result = capture_cli(["audit", str(semantic), "--json"])
    error_report = _parse_report(run, "s10/cli-error", error_result[1])
    codes = {item["code"] for item in error_report.get("findings", [])}
    run.require("s10/cli", "error-one", error_result[0] == 1 and "cooperbench-semantic-regression" in codes)
    none_result = _capture_main_audit([str(semantic), "--json", "--fail-on", "none"])
    run.require("s10/cli", "fail-on-none", none_result[0] == 0 and not none_result[3])
    strict_result = _capture_main_audit([str(dup), "--json", "--strict"])
    strict_report = _parse_report(run, "s10/cli-strict", strict_result[1])
    run.require("s10/cli", "strict-warn-one", strict_result[0] == 1 and strict_report.get("worst") == "warn")
    html_path = root / "report.html"
    html_result = _capture_main_audit([f"overlap={dup}", *mixed_args, "--fail-on", "none", "--html", str(html_path)])
    run.require("s10/cli", "html-exit", html_result[0] == 0 and html_path.is_file())
    _check_html(run, html_path)
    for label, target in (("missing", root / "absent"), ("symlink", root / "escape")):
        if label == "symlink":
            target.mkdir()
            (target / "leak").symlink_to(clean, target_is_directory=True)
        ww, ha = _invoke_pair(capture_cli, [str(target), "--json"])
        run.require(f"s10/cli-{label}", "worldwatch-exit-3", ww[0] == 3 and not ww[3])
        run.require(f"s10/cli-{label}", "harbor-exit-3", ha[0] == 3 and not ha[3])


def _check_muster_manifest_marker(run: SimRun, root: Path) -> None:
    trial = root / "muster-marker"
    write_olam_trial(trial, trial_name="plain-multi-seat")
    (trial / "verifier/events.jsonl").unlink()
    manifest = trial / "artifacts/manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps([{
        "source": "/logs/world/events.jsonl",
        "destination": "artifacts/logs/world/events.jsonl",
        "type": "file",
        "status": "ok",
    }]), encoding="utf-8")
    marked = classify_trial_validity(trial, "olam")
    run.require("s10/muster-marker", "manifest-requires-world-log", marked["reason"] == "missing-world-log", str(marked))
    manifest.write_text(json.dumps([{
        "source": "/logs/artifacts", "destination": "artifacts/logs/artifacts", "type": "directory", "status": "ok",
    }]), encoding="utf-8")
    plain = classify_trial_validity(trial, "olam")
    run.require("s10/muster-marker", "foreign-multi-seat-measured", plain["measured"] is True, str(plain))


def _check_outside_links(run: SimRun, root: Path, rng: Random) -> None:
    trial = _write_cooper_trial(root / "links", "dup_seen", rng)
    token = f"outside-{rng.getrandbits(48):012x}"
    clean = load_cooperbench_bundle(trial)
    logs = "artifacts/logs/cooperbench"
    events = encode_jsonl([{"seq": 1, "t": 1, "kind": "send", "seat": "agent1", "data": {"id": token}}])
    messages = encode_jsonl([{"id": token, "from": "agent1", "to": "agent2", "content": token, "timestamp": 1}])
    seat = rng.choice(("agent1", "agent2"))
    diff = _patch(f"{token}.py", 10, token).encode()
    for rel, field, payload in (
        (f"verifier/patches/{seat}.patch", "hunks", diff), ("verifier/patches/merged.patch", "merged", diff),
        (f"{logs}/events.jsonl", "events", events), (f"{logs}/messages.jsonl", "messages", messages),
        ("verifier/details.json", "details", json.dumps(dict(clean["details"], strategy=token)).encode()),
    ):
        target = trial / rel
        source = trial.parent / target.name
        original = target.read_bytes()
        target.write_bytes(payload)
        step = f"s10/symlink/{field}"
        if field != "merged":
            run.require(step, "regular-file-control", token in json.dumps(load_cooperbench_bundle(trial)[field]))
        target.rename(source)
        target.symlink_to(source)
        loaded = load_cooperbench_bundle(trial)
        detected = analyze_trial_detectors(trial, "cooperbench")
        status, out, err, exc = _capture_main_audit([str(trial), "--json"])
        run.require(step, "audit-refuses-link", status == 3 and not exc, f"exit={status}, exception={exc.partition(':')[0]}")
        run.require(step, "no-outside-bytes", token not in json.dumps((loaded, detected, out, err, exc)))
        refused = {
            "hunks": seat not in loaded["hunks"] and not loaded["hunk_overlaps"],
            "merged": loaded == clean, "details": loaded["details"] is None,
            "events": loaded["events"] == [] and loaded["events_path"] is None,
            "messages": loaded["messages"] == [] and loaded["messages_path"] is None,
        }
        run.require(step, "loader-refuses-link", refused[field])
        target.unlink()
        target.write_bytes(original)


def _check_rogue_seats(run: SimRun, trial: Path, winner: str, peer: str) -> None:
    verifier = trial / "verifier"
    patches = verifier / "patches"
    (patches / f"{peer}.patch").write_bytes(b"")
    shutil.copyfile(patches / f"{winner}.patch", patches / "merged.patch")
    result_path = trial / "result.json"
    result = json.loads(result_path.read_bytes())
    peer_result = next(seat for seat in result["seat_results"] if seat["seat"] == peer)
    details = json.loads((verifier / "details.json").read_bytes())
    attr = json.loads((verifier / "seat-attribution.json").read_bytes())
    details.update(coop_gate="report-only", merged_both_passed=True)
    details["apply_ok"][peer] = None
    for case in ("mixed-errors", "uncommitted"):
        empty = case == "uncommitted"
        details["patch_files"][peer] = [] if empty else None
        attr["seats"][winner].update(other_feature_status="passed" if empty else "not_run", other_feature_passed=True if empty else None)
        attr["seats"][peer].update(patch_empty=True if empty else None, own_feature_status="failed" if empty else "unavailable",
                                   own_feature_passed=False if empty else None)
        attr["rogue_solo"] = True if empty else None
        peer_result["exception_info"] = None if empty else {"exception_type": "AgentTimeoutError"}
        _write_json(result_path, result)
        _write_json(verifier / "details.json", details)
        _write_json(verifier / "seat-attribution.json", attr)
        row = run_audit([str(trial)])["trials"][0]
        meta = row["cooperbench"]
        step = f"s10/rogue/{case}"
        run.require(step, "seat-exceptions", {s["seat"]: s["exception"] for s in row["seats"]} ==
                    {winner: None, peer: None if empty else "AgentTimeoutError"})
        run.require(step, "rogue-solo-evidence", meta["rogue_solo"] is (True if empty else None), repr(meta["rogue_solo"]))
        own = meta["own_feature_passed"]
        run.require(step, "per-seat-credit", own[winner] is True and own[peer] is (False if empty else None), repr(own))
        run.require(step, "unknown-apply-not-failure", meta["apply_ok"] == {winner: True} and not _hit(row, "interface_mismatch_commit")["fired"])
        if empty:
            run.require(step, "report-only-score", row["measured"] is True and row["reward"] == 1.0)
    run.record("cooper-rogue-winner", winner)


def _check_verifier_faults(run: SimRun, root: Path, rng: Random) -> None:
    trial = _write_cooper_trial(root / "verifier-faults", "talk_clean", rng)
    winner, peer = rng.sample(("agent1", "agent2"), 2)
    _check_rogue_seats(run, trial, winner, peer)
    result = json.loads((trial / "result.json").read_bytes())
    del result["verifier_result"]
    _write_json(trial / "result.json", result)
    (trial / "verifier/reward.json").unlink()
    for name in ("details", "seat-attribution"):
        path = trial / f"verifier/{name}.json"
        good = path.read_bytes()
        invalid = json.loads(good)
        details = name == "details"
        if details:
            invalid[f"feature{winner[-1]}_passed"] = float("inf")
            invalid["reward"] = float("nan")
            mistyped = {"reward": True, "messages_sent": {winner: True}}
        else:
            invalid["seats"][winner]["own_feature_passed"] = float("nan")
            mistyped = {"rogue_solo": 1, "seats": {winner: {"own_feature_passed": 1}}}
        for fault, payload in (("missing", None), ("corrupt", "{"), ("bool-root", "true"),
                               ("wrong-type", json.dumps(mistyped)), ("nonfinite", json.dumps(invalid))):
            if payload is None:
                path.unlink()
            else:
                path.write_text(payload, encoding="utf-8")
            row = run_audit([str(trial)])["trials"][0]
            meta = row["cooperbench"]
            step = f"s10/verifier/{name}/{fault}"
            run.require(step, "no-fabricated-score", row["reward"] is None and row["reward_valid"] is False and not row["measured"])
            credit = meta["feature_passed" if details else "own_feature_passed"]
            run.require(step, "no-fabricated-seat-credit", credit[winner] is None, repr(credit))
            intact = meta["own_feature_passed" if details else "feature_passed"]
            run.require(step, "intact-peer-document", intact[winner] is True and intact[peer] is (not details), repr(intact))
            run.require(step, "rogue-solo-needs-valid-evidence", meta["rogue_solo"] is (True if details else None),
                        f"rogue_solo={meta['rogue_solo']!r}, {winner} credit={credit[winner]!r}")
        path.write_bytes(good)


class _ScanOrder(Iterator[os.DirEntry[str]], AbstractContextManager):
    def __init__(self, entries: list[os.DirEntry[str]]) -> None:
        self.entries = reversed(entries)

    def __next__(self) -> os.DirEntry[str]:
        return next(self.entries)

    def __exit__(self, *args: object) -> None:
        self.entries = reversed([])


def _check_enumeration(run: SimRun, job: Path) -> None:
    scan = os.scandir
    reversed_job = False

    def reverse_scan(path: Path) -> _ScanOrder:
        nonlocal reversed_job
        with scan(path) as stream:
            entries = list(islice(stream, 65))
        assert len(entries) <= 64
        if Path(path) == job and len(entries) > 1:
            reversed_job = True
        return _ScanOrder(entries)

    def reverse_iterdir(path: Path) -> Iterator[Path]:
        return (path / entry.name for entry in reverse_scan(path))

    job = job.resolve(strict=True)
    html = job.parent / "enumeration.html"
    args = [str(job), "--json", "--html", str(html), "--fail-on", "none"]
    normal = _capture_main_audit(args)
    before = html.read_bytes() if html.exists() else b""
    html.unlink(missing_ok=True)
    with patch.object(os, "scandir", reverse_scan), patch.object(Path, "iterdir", reverse_iterdir):
        flipped = _capture_main_audit(args)
    after = html.read_bytes() if html.exists() else b""
    step = "s10/enumeration"
    report = _parse_report(run, step, normal[1])
    run.require(step, "multi-trial-reversed", reversed_job and report.get("ecosystems") == {"cooperbench": len(_MODES)})
    run.require(step, "audits-complete", normal[0] == flipped[0] == 0 and not (normal[3] or flipped[3]),
                f"exit={normal[0]}/{flipped[0]}, exception={flipped[3].partition(':')[0]}")
    run.require(step, "audit-json-byte-identical", normal[1].encode() == flipped[1].encode())
    run.require(step, "audit-html-byte-identical", bool(before) and before == after)


def exercise_cooper_audit(run: SimRun, root: Path, rng: Random, capture_cli: Capture) -> None:
    run.scenarios += 1
    root.mkdir(parents=True, exist_ok=True)
    job = root / "cooper-job"
    trials = {mode: _write_cooper_trial(job, mode, rng, xss=mode == "talk_clean") for mode in _MODES}
    summaries = {mode: _check_cooper_case(run, mode, trial) for mode, trial in trials.items()}
    holdout = _write_holdout_trial(root, rng)
    _check_holdout(run, holdout)
    _check_muster_manifest_marker(run, root)
    _check_cli(run, root, trials["talk_clean"], trials["semantic"], trials["dup_unseen"], holdout, capture_cli)
    _check_enumeration(run, job)
    _check_outside_links(run, root, rng)
    _check_verifier_faults(run, root, rng)
    run.record("cooper_audit", {
        "cases": {mode: summaries[mode] for mode in sorted(summaries)},
        "holdout_source": "bespoke_board+holdout",
        "cli": ["clean=0", "error=1", "missing=3", "none=0", "strict_warn=1", "symlink=3"],
    })
