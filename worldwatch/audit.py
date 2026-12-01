from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from worldwatch._audit_checks import (
    CORE_DETECTORS,
    assert_valid_options,
    audit_arm_health,
    audit_comparability,
    audit_cooperbench,
    build_validity,
    finding,
    low_coverage_finding,
    verdict_for,
)
from worldwatch._audit_discover import ArmSpec, discover_arm_specs
from worldwatch._io import discover_trials, read_tolerant_json_object
from worldwatch._trial import SeatInfo, TrialBundle, load_trial_bundle
from worldwatch.detectors import analyze_trial_detectors
from worldwatch.model import (
    DEFAULT_STALL_SECONDS,
    DETECTOR_NAMES,
    MAX_REPORT_JSON_NODES,
    InputError,
    as_map,
    canonical_json,
    finite_float,
    sanitize_surrogates,
    validate_json_tree,
)
from worldwatch.render import shorten, table
from worldwatch.step_join import DEFAULT_STEP_MARGIN_S, join_trial_steps
from worldwatch.validity import classify_trial_validity

_TASK_JUNK = re.compile(r"[^a-z0-9_-]+")
_LIMIT_DEFAULTS = {
    "timeout_multiplier": 1.0, "agent_timeout_multiplier": None,
    "verifier_timeout_multiplier": None, "agent_setup_timeout_multiplier": None,
    "environment_build_timeout_multiplier": None,
    "agent.override_timeout_sec": None, "agent.override_setup_timeout_sec": None,
    "agent.max_timeout_sec": None, "environment.override_cpus": None,
    "environment.override_memory_mb": None, "environment.override_storage_mb": None,
    "environment.override_gpus": None, "verifier.override_timeout_sec": None,
    "verifier.max_timeout_sec": None, "verifier.disable": False,
}


def _nested(doc: Mapping[str, Any], dotted: str) -> Any:
    value: Any = doc
    for part in dotted.split("."):
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def _task_key(name: str) -> str:
    base = name.strip().rsplit("/", 1)[-1].lower()
    return _TASK_JUNK.sub("-", base).strip("-") or name


def _conditions(config: Mapping[str, Any]) -> dict[str, Any]:
    output = {}
    for key, default in _LIMIT_DEFAULTS.items():
        value = _nested(config, key)
        if value != default:
            output[key] = value
    return output


def _arm_shell(spec: ArmSpec) -> dict[str, Any]:
    jobs = []
    for path in spec.jobs:
        result, _ = read_tolerant_json_object(path / "result.json", root=path)
        doc = result or {}
        planned = doc.get("n_total_trials")
        retries = _nested(doc, "stats.n_retries")
        jobs.append({
            "path": str(path),
            "n_total_trials": planned if isinstance(planned, int) and not isinstance(planned, bool) else None,
            "n_retries": retries if isinstance(retries, int) and not isinstance(retries, bool) else 0,
        })
    return {
        "arm": spec.label,
        "path": str(spec.path),
        "jobs": jobs,
        "mixed_jobs": spec.mixed_jobs,
    }


def _public_seat(seat: SeatInfo) -> dict[str, Any]:
    atif = seat.atif
    return {
        "seat": seat.seat,
        "facing": seat.facing,
        "under_test": seat.under_test,
        "agent_name": seat.agent_name,
        "model_name": seat.model_name,
        "is_model": seat.is_model,
        "exception": seat.exception,
        "exit_code": seat.exit_code,
        "started_at": seat.started_at.isoformat() if seat.started_at else None,
        "finished_at": seat.finished_at.isoformat() if seat.finished_at else None,
        "agent_steps": atif.agent_steps if atif and atif.problem is None else None,
        "llm_calls": atif.llm_calls if atif and atif.problem is None else None,
        "last_step_at": atif.last_step_at.isoformat() if atif and atif.last_step_at else None,
        "cost_usd": atif.cost_usd if atif else None,
    }


def _identity(bundle: TrialBundle, result: Mapping[str, Any]) -> tuple[str | None, str | None, str | None]:
    agents = []
    models = []
    versions = []
    for seat in bundle.seats:
        agents.append(f"{seat.seat}={seat.agent_name or '-'}")
        models.append(f"{seat.seat}={seat.model_name or '-'}")
    raw_records = result.get("seat_results")
    if isinstance(raw_records, list):
        for record in raw_records:
            version = _nested(as_map(record), "agent_info.version")
            if isinstance(version, str):
                versions.append(version)
    single_version = _nested(result, "agent_info.version")
    if isinstance(single_version, str):
        versions.append(single_version)
    return (
        ",".join(agents) or None,
        ",".join(models) or None,
        ",".join(sorted(set(versions))) or None,
    )


def _tokens_known(result: Mapping[str, Any], bundle: TrialBundle) -> bool:
    records = result.get("seat_results")
    if isinstance(records, list) and records:
        model_seats = {seat.seat for seat in bundle.seats if seat.is_model}
        values = [
            _nested(as_map(record), "agent_result.n_input_tokens")
            for record in records
            if as_map(record).get("seat") in model_seats
        ]
    else:
        values = [_nested(result, "agent_result.n_input_tokens")]
    return any((number := finite_float(value)) is not None and number > 0 for value in values)


def _cooper_meta(bundle: TrialBundle) -> dict[str, Any] | None:
    if bundle.ecosystem != "cooperbench":
        return None
    extra = as_map(getattr(bundle, "extra_meta", {}))
    keys = (
        "comms_mode", "merge_ok", "strategy", "apply_ok", "patch_files", "dropped_files",
        "hunk_overlaps", "rogue_solo", "feature_passed", "own_feature_passed",
        "messages_sent", "messages_received", "events_capped",
    )
    output = {key: extra.get(key) for key in keys if key in extra}
    cooper = as_map(extra.get("cooperbench"))
    if cooper.get("errors"):
        output["errors"] = cooper["errors"]
    return output


def _format_label(ecosystem: str, bundle: TrialBundle, events_total: int) -> str:
    if ecosystem == "agent_system":
        return "agent-system"
    if ecosystem == "cooperbench":
        return "cooperbench"
    if ecosystem == "bespoke":
        return "bespoke-mac"
    if events_total > 0:
        return "olam-seats"
    if len(bundle.seats) > 1 or any(seat.seat != "agent" for seat in bundle.seats):
        return "harbor-multi"
    return "harbor"


def _join_public(joined: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if joined is None:
        return None
    seats = []
    for raw in joined.get("seats", []):
        seat = dict(as_map(raw))
        seat.pop("steps", None)
        seats.append(seat)
    return {
        "joined": joined.get("joined"),
        "join_status": joined.get("join_status"),
        "event_source": joined.get("event_source"),
        "events_recognized": joined.get("events_recognized", 0),
        "seats_joined": joined.get("seats_joined", 0),
        "seats_total": joined.get("seats_total", 0),
        "summary": joined.get("summary", {}),
        "seats": seats,
    }


def _trial_metadata(trial_dir: Path, bundle: TrialBundle) -> dict[str, Any]:
    result, _ = read_tolerant_json_object(trial_dir / "result.json", root=trial_dir)
    config, _ = read_tolerant_json_object(trial_dir / "config.json", root=trial_dir)
    lock, _ = read_tolerant_json_object(trial_dir / "lock.json", root=trial_dir)
    if lock is None:
        lock, _ = read_tolerant_json_object(trial_dir.parent / "lock.json", root=trial_dir.parent)
    result_map, config_map = result or {}, config or {}
    effective = as_map(result_map.get("config")) or config_map
    agent, model, version = _identity(bundle, result_map)
    environment = _nested(effective, "environment.type") or _nested(effective, "environment.import_path")
    return {
        "task": _task_key(bundle.task_name),
        "task_name": bundle.task_name,
        "task_checksum": result_map.get("task_checksum") if isinstance(result_map.get("task_checksum"), str) else None,
        "agent": agent,
        "model": model,
        "agent_version": version,
        "environment": str(environment) if environment is not None else None,
        "dataset": result_map.get("source") if isinstance(result_map.get("source"), str) else None,
        "harbor_version": _nested(lock or {}, "harbor.version"),
        "conditions": _conditions(effective),
        "tokens_known": _tokens_known(result_map, bundle),
    }


def _analyze_trial(
    trial_dir: Path,
    ecosystem: str,
    arm: str,
    *,
    stall_seconds: float,
    margin_s: float,
    skip_detectors: bool, skip_step_join: bool,
) -> dict[str, Any]:
    bundle = load_trial_bundle(trial_dir, ecosystem)
    validity = classify_trial_validity(trial_dir, ecosystem, stall_seconds, bundle=bundle)
    joined = None if skip_step_join else join_trial_steps(
        trial_dir, ecosystem, margin_s=margin_s, bundle=bundle
    )
    if skip_detectors:
        detected = None
    elif joined is None:
        detected = analyze_trial_detectors(trial_dir, ecosystem, bundle=bundle)
    else:
        detected = analyze_trial_detectors(trial_dir, ecosystem, step_join=joined, bundle=bundle)
    events_total = int(
        (joined or detected or {}).get("events_count", 0)
    )
    metadata = _trial_metadata(trial_dir, bundle)
    cost = bundle.cost_usd if bundle.cost_usd is not None and math.isfinite(bundle.cost_usd) else None
    row = {
        "arm": arm,
        "trial": bundle.trial_name,
        "path": str(trial_dir),
        "ecosystem": ecosystem,
        "format": _format_label(ecosystem, bundle, events_total),
        "result_state": bundle.result_state,
        "reward": bundle.reward,
        "reward_valid": bundle.reward_valid,
        "measured": bool(validity.get("measured")),
        "reason": validity.get("reason"),
        "validity": validity,
        "exception": bundle.exception,
        "started_at": bundle.started_at.isoformat() if bundle.started_at else None,
        "finished_at": bundle.finished_at.isoformat() if bundle.finished_at else None,
        "cost_usd": cost,
        "seats": [_public_seat(seat) for seat in bundle.seats],
        "step_join": _join_public(joined),
        "events_total": events_total,
        "events_recognized": int((joined or {}).get("events_recognized", 0)),
        "triggered": list((detected or {}).get("triggered", [])),
        "detectors": (detected or {}).get("detectors", {}),
        "applicable": (detected or {}).get("applicable"),
        "detector_chain_ok": (detected or {}).get("chain_ok"),
        "cooperbench": _cooper_meta(bundle),
        **metadata,
    }
    assert row["events_total"] >= 0 and row["events_recognized"] >= 0
    return row


def _selected_detectors(pack: str) -> list[str]:
    assert pack in ("all", "core", "muster")
    if pack == "core":
        return [name for name in DETECTOR_NAMES if name in CORE_DETECTORS]
    if pack == "muster":
        return [name for name in DETECTOR_NAMES if name not in CORE_DETECTORS]
    return list(DETECTOR_NAMES)


def _summarize_detector(name: str, rows: Sequence[Mapping[str, Any]], skipped: bool) -> dict[str, Any]:
    applicable = 0
    flagged = 0
    hits = 0
    explicit = False
    for row in rows:
        raw_applicable = row.get("applicable")
        explicit = explicit or isinstance(raw_applicable, list)
        applies = name in raw_applicable if isinstance(raw_applicable, list) else name in as_map(row.get("detectors"))
        if not applies:
            continue
        applicable += 1
        hit = as_map(as_map(row.get("detectors")).get(name))
        flagged += int(hit.get("fired") is True)
        hits += int(hit.get("count", 0) or 0)
    if flagged:
        status = "fired"
        reason = f"{flagged} of {applicable} applicable trials flagged"
    elif applicable:
        status = "clear"
        reason = f"No hits in {applicable} applicable trials"
    elif skipped or not rows or not any(int(row.get("events_total", 0)) for row in rows):
        status = "no_data"
        reason = "Detectors skipped" if skipped else "No trial supplied the required events or trajectories"
    elif explicit:
        status = "not_applicable"
        reason = "No selected trial format supplies data for this detector"
    else:
        status = "no_data"
        reason = "Detector applicability data is unavailable"
    return {
        "status": status,
        "pack": "core" if name in CORE_DETECTORS else "muster",
        "applicable_trials": 0 if skipped else applicable,
        "trials_flagged": 0 if skipped else flagged,
        "total_hits": 0 if skipped else hits,
        "rate": None if skipped or applicable == 0 else round(flagged / applicable, 6),
        "reason": reason,
    }


def _detector_report(rows: Sequence[Mapping[str, Any]], pack: str, skipped: bool) -> dict[str, Any]:
    names = _selected_detectors(pack)
    return {
        "skipped": skipped,
        "pack": pack,
        "detector_names": names,
        "summary": {name: _summarize_detector(name, rows, skipped) for name in names},
    }


def _detector_findings(rows: Sequence[Mapping[str, Any]], pack: str, skipped: bool) -> list[dict[str, Any]]:
    if skipped:
        return []
    selected = set(_selected_detectors(pack))
    output = []
    for row in rows:
        for name in sorted(selected & set(as_map(row.get("detectors")))):
            hit = as_map(as_map(row.get("detectors")).get(name))
            if hit.get("fired") is not True:
                continue
            output.append(finding(
                name, "warn", "behavior", str(row["arm"]),
                f"Detector {name} fired with {int(hit.get('count', 0) or 0)} hits.",
                "Inspect the cited events and seats; reproduce the behavior before changing the score.",
                trial=str(row["trial"]),
                evidence={"seats": hit.get("seats", []), "count": hit.get("count", 0), **as_map(hit.get("evidence"))},
                detail={"detector": name},
            ))
    return output


def _step_join_findings(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    output = []
    for row in rows:
        joined = row.get("step_join")
        if not isinstance(joined, Mapping):
            continue
        for seat in joined.get("seats", []):
            if seat.get("joined") or seat.get("join_reason") == "scripted_no_trajectory":
                continue
            output.append(finding(
                "step-join-unjoined", "warn", "health", str(row["arm"]),
                f"Seat {seat.get('seat')} did not join events to ATIF steps: {seat.get('join_reason')}.",
                "Provide a valid ATIF trajectory with timestamps aligned to the event log.",
                trial=str(row["trial"]), seat=str(seat.get("seat")),
                evidence={"join_reason": seat.get("join_reason"), "events_unmatched": seat.get("events_unmatched")},
            ))
    return output


def _coverage(rows: Sequence[Mapping[str, Any]], skip_step_join: bool, skip_detectors: bool) -> dict[str, Any]:
    events_total = sum(int(row["events_total"]) for row in rows)
    recognized = sum(int(row["events_recognized"]) for row in rows)
    joined = sum(int((row.get("step_join") or {}).get("seats_joined", 0)) for row in rows)
    scripted = sum(1 for row in rows for seat in (row.get("step_join") or {}).get("seats", []) if seat.get("join_reason") == "scripted_no_trajectory")
    seats = sum(int((row.get("step_join") or {}).get("seats_total", 0)) for row in rows) - scripted
    assert 0 <= joined <= seats
    low = (events_total > 0 and recognized / events_total < 0.5) or (seats > 0 and joined / seats < 0.5)
    return {
        "events_total": events_total,
        "events_recognized": recognized,
        "seats_joined": joined,
        "seats_total": seats,
        "seats_scripted_no_trajectory": scripted,
        "trajectory_cost_known": sum(1 for row in rows if row.get("cost_usd") is not None),
        "low_coverage_warning": low,
        "step_join_skipped": skip_step_join,
        "detectors_skipped": skip_detectors,
    }


def run_audit(
    targets: list[str],
    *,
    split: bool = False,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    max_unmeasured_rate: float = 0.10,
    alpha: float = 0.05,
    margin_s: float = DEFAULT_STEP_MARGIN_S,
    skip_detectors: bool = False,
    skip_step_join: bool = False,
    pack: str = "all",
) -> dict[str, Any]:
    if not (0.0 <= max_unmeasured_rate <= 1.0 and math.isfinite(max_unmeasured_rate)):
        raise InputError("max_unmeasured_rate must be in [0, 1]")
    if not (0.0 < alpha < 1.0 and math.isfinite(alpha)):
        raise InputError("alpha must be in (0, 1)")
    if not (stall_seconds > 0.0 and math.isfinite(stall_seconds)):
        raise InputError("stall_seconds must be positive")
    if not (margin_s >= 0.0 and math.isfinite(margin_s)):
        raise InputError("margin_s must be non-negative")
    if pack not in ("all", "core", "muster"):
        raise InputError("pack must be all, core, or muster")
    assert_valid_options(max_unmeasured_rate, alpha, stall_seconds, margin_s)
    specs = discover_arm_specs(targets, split=split)
    shells = [_arm_shell(spec) for spec in specs]
    rows = []
    for spec in specs:
        discovered = spec.trials or tuple(discover_trials(spec.path))
        for trial_dir, ecosystem in discovered:
            rows.append(_analyze_trial(
                trial_dir, ecosystem, spec.label, stall_seconds=stall_seconds,
                margin_s=margin_s, skip_detectors=skip_detectors, skip_step_join=skip_step_join,
            ))
    rows.sort(key=lambda row: (row["arm"], row["task"], row["trial"], row["path"]))
    arms, validity, findings = build_validity(shells, rows, max_unmeasured_rate, alpha)
    for arm in shells:
        findings.extend(audit_arm_health(arm, [row for row in rows if row["arm"] == arm["arm"]]))
    findings.extend(audit_comparability(arms, rows))
    for row in rows:
        findings.extend(audit_cooperbench(row))
    findings.extend(_step_join_findings(rows))
    coverage = _coverage(rows, skip_step_join, skip_detectors)
    findings.extend(low_coverage_finding(coverage))
    findings.extend(_detector_findings(rows, pack, skip_detectors))
    findings.sort(key=lambda item: (
        ("error", "warn", "note").index(item["severity"]), item["code"], item["arm"],
        item.get("trial") or "", item.get("seat") or "", item["message"],
    ))
    verdict, passed, worst, counts = verdict_for(findings)
    report = {
        "schema_version": "harbor-audit/v1",
        "verdict": verdict,
        "passed": passed,
        "worst": worst,
        "counts": counts,
        "options": {
            "split": split, "stall_seconds": stall_seconds,
            "max_unmeasured_rate": max_unmeasured_rate, "alpha": alpha, "margin_s": margin_s,
            "skip_detectors": skip_detectors, "skip_step_join": skip_step_join, "pack": pack,
        },
        "coverage": coverage,
        "ecosystems": {eco: sum(row["ecosystem"] == eco for row in rows) for eco in sorted({row["ecosystem"] for row in rows})},
        "arms": arms,
        "validity": validity,
        "detectors": _detector_report(rows, pack, skip_detectors),
        "trials": rows,
        "findings": findings,
    }
    validate_json_tree(report, max_nodes=MAX_REPORT_JSON_NODES)
    return report


def audit_json(report: Mapping[str, Any]) -> str:
    validate_json_tree(report, max_nodes=MAX_REPORT_JSON_NODES)
    return sanitize_surrogates(json.dumps(
        report, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False
    ))


def _render_findings(report: Mapping[str, Any], notes: bool) -> list[str]:
    lines = ["", "Findings"]
    findings = [
        item for item in report.get("findings", [])
        if notes or item.get("severity") != "note"
    ]
    if not findings:
        lines.append("  none at the selected severity")
        return lines
    for item in findings:
        location = str(item["arm"])
        if item.get("trial"):
            location += f"/{item['trial']}"
        if item.get("seat"):
            location += f"/{item['seat']}"
        lines.append(f"  {str(item['severity']).upper()} {item['code']} [{location}]")
        lines.append(f"    {item['message']}")
        if item.get("evidence"):
            lines.append(f"    evidence: {canonical_json(item['evidence'], max_nodes=MAX_REPORT_JSON_NODES)}")
        lines.append(f"    fix: {item['fix']}")
    return lines


def _render_runs(report: Mapping[str, Any]) -> list[str]:
    rows = [
        [
            shorten(str(arm["arm"]), 32), arm["total_trials"], arm["measured"], arm["unmeasured"],
            f"{100 * float(arm['unmeasured_rate']):.1f}%",
            "n/a" if arm["mean_measured_reward"] is None else f"{float(arm['mean_measured_reward']):.4f}",
            ", ".join(f"{key}:{value}" for key, value in arm["attrition_by_reason"].items()) or "-",
        ]
        for arm in report.get("arms", [])
    ]
    return ["", "Runs", table(
        ["arm", "trials", "measured", "unmeasured", "attrition", "mean", "reasons"],
        rows, right=(1, 2, 3, 4, 5),
    )]


def _render_checks(report: Mapping[str, Any]) -> list[str]:
    detectors = as_map(report.get("detectors"))
    summary = as_map(detectors.get("summary"))
    rows = []
    for name in detectors.get("detector_names", []):
        item = as_map(summary.get(name))
        if item.get("status") == "clear":
            continue
        rows.append([
            name, item.get("pack"), item.get("status"), item.get("applicable_trials"),
            item.get("trials_flagged"), item.get("total_hits"),
            "n/a" if item.get("rate") is None else f"{100 * float(item['rate']):.1f}%",
            item.get("reason"),
        ])
    if not rows:
        return ["", "Non-clear checks", "  none"]
    return ["", "Non-clear checks", table(
        ["check", "pack", "status", "applicable", "flagged", "hits", "rate", "reason"],
        rows, right=(3, 4, 5, 6),
    )]


def render_audit(report: Mapping[str, Any], *, notes: bool = False) -> str:
    measured = sum(int(arm["measured"]) for arm in report.get("arms", []))
    unmeasured = sum(int(arm["unmeasured"]) for arm in report.get("arms", []))
    coverage = as_map(report.get("coverage"))
    counts = as_map(report.get("counts"))
    lines = [
        f"{report['verdict']} — measured={measured} unmeasured={unmeasured}",
        f"Score trust: error={counts.get('error', 0)} warn={counts.get('warn', 0)} note={counts.get('note', 0)}",
        "Coverage: "
        f"events={coverage.get('events_recognized', 0)}/{coverage.get('events_total', 0)} recognized; "
        f"seats={coverage.get('seats_joined', 0)}/{coverage.get('seats_total', 0)} joined"
        + (f" (+{coverage['seats_scripted_no_trajectory']} scripted, no trajectory)" if coverage.get("seats_scripted_no_trajectory") else "")
        + "; " + f"cost known={coverage.get('trajectory_cost_known', 0)}; "
        f"low_coverage={str(coverage.get('low_coverage_warning', False)).lower()}",
    ]
    lines.extend(_render_findings(report, notes))
    lines.extend(_render_runs(report))
    lines.extend(_render_checks(report))
    return sanitize_surrogates("\n".join(lines))