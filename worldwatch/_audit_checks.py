from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from worldwatch.model import as_map, finite_float
from worldwatch.validity import fisher_exact_two_sided

CORE_DETECTORS = frozenset({
    "dup_unseen", "dup_seen", "silent_seat", "tool_friction_storm", "message_neglect_decay",
    "interface_mismatch_commit", "token_budget_hoarding", "phantom_success_report", "early_stop_with_budget",
})
_SEVERITIES = ("error", "warn", "note")
_CONTROL_AGENTS = frozenset({"oracle", "nop"})
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|testing)(?:/|$)|(?:^|/)test_[^/]+\.py$|(?:^|/)[^/]+_test\.py$",
    re.IGNORECASE,
)


def finding(
    code: str,
    severity: str,
    category: str,
    arm: str,
    message: str,
    fix: str,
    *,
    trial: str | None = None,
    seat: str | None = None,
    evidence: Mapping[str, Any] | None = None,
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    assert severity in _SEVERITIES
    assert category in {
        "score_trust", "integrity", "validity", "comparability", "health", "behavior", "accounting", "cooperbench",
    }
    return {
        "code": code,
        "severity": severity,
        "category": category,
        "arm": arm,
        "trial": trial,
        "seat": seat,
        "message": message,
        "evidence": dict(evidence or {}),
        "fix": fix,
        "detail": dict(detail or {}),
    }


def verdict_for(findings: Sequence[Mapping[str, Any]]) -> tuple[str, bool, str | None, dict[str, int]]:
    counts = {severity: 0 for severity in _SEVERITIES}
    for item in findings:
        severity = str(item["severity"])
        assert severity in counts
        counts[severity] += 1
    worst = next((severity for severity in _SEVERITIES if counts[severity]), None)
    verdict = "FAIL" if worst == "error" else ("WARN" if worst == "warn" else "PASS")
    return verdict, worst != "error", worst, counts


def _rate(part: int, whole: int) -> float:
    assert 0 <= part <= whole and whole > 0
    return round(part / whole, 6)


def _task_groups(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["task"]), []).append(row)
    return grouped


def _job_findings(arm: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    output = []
    name = str(arm["arm"])
    retries = 0
    for job in arm.get("jobs", []):
        planned = job.get("n_total_trials")
        found = sum(1 for row in rows if Path(str(row["path"])).parent == Path(str(job["path"])))
        retries += int(job.get("n_retries") or 0)
        if isinstance(planned, int) and not isinstance(planned, bool) and found < planned:
            output.append(finding(
                "incomplete-job", "error", "score_trust", name,
                f"Job {Path(str(job['path'])).name} planned {planned} trials; only {found} finished trials are present.",
                "Finish the job or restore its missing trial results before scoring it.",
                evidence={"job": str(job["path"]), "planned": planned, "found": found},
            ))
    if retries:
        output.append(finding(
            "retried-trials", "note", "health", name,
            f"Harbor repeated {retries} attempts and replaced their earlier results.",
            "Interpret attempt counts as retained results, not total executions.",
            evidence={"retries": retries}))
    return output


def _attempt_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    counts = Counter(len(group) for group in _task_groups(rows).values())
    output = []
    if len(counts) > 1:
        output.append(finding(
            "uneven-attempts", "warn", "comparability", arm,
            f"Tasks have different attempt counts: {dict(sorted(counts.items()))}.",
            "Run the same number of independent attempts for every task.",
            detail={"attempts_by_count": {str(k): v for k, v in sorted(counts.items())}}))
    if counts and max(counts) == 1:
        output.append(finding(
            "single-attempt", "note", "comparability", arm,
            "Every task has one retained trial, so rerun noise cannot be estimated within this arm.",
            "Run at least three independent attempts per task before comparing close scores.",
        ))
    return output


def _control_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    controls = []
    for row in rows:
        names = [str(s.get("agent_name") or "") for s in row.get("seats", []) if s.get("under_test")]
        if names and all(name.rpartition("=")[2].lower() in _CONTROL_AGENTS for name in names):
            controls.append(str(row["trial"]))
    if not controls or len(controls) == len(rows):
        return []
    return [finding(
        "control-agent-trials", "error", "score_trust", arm,
        f"{len(controls)} control-agent trials are mixed with real attempts.",
        "Separate oracle and nop runs into their own control arm.",
        detail={"trials": sorted(controls)[:200]})]


def _mixed_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    output = []
    for field in ("agent", "agent_version", "model", "environment", "dataset", "harbor_version"):
        values = Counter(str(row[field]) for row in rows if row.get(field) is not None)
        if len(values) > 1:
            output.append(finding(
                "mixed-arm", "warn", "comparability", arm,
                f"The arm mixes {len(values)} values of {field}: {dict(sorted(values.items()))}.",
                f"Keep {field} constant within a comparison arm.",
                detail={"field": field, "values": dict(sorted(values.items()))},
            ))
    return output


def _limit_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    changed: Counter[str] = Counter()
    for row in rows:
        for key, value in as_map(row.get("conditions")).items():
            changed[f"{key}={value}"] += 1
    if not changed:
        return []
    return [finding(
        "non-default-limits", "warn", "comparability", arm,
        f"Trials override task-default limits: {', '.join(sorted(changed)[:8])}.",
        "Restore default limits or compare only arms with identical overrides.",
        detail={"settings": dict(sorted(changed.items()))})]


def _identity_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    checksums: dict[str, set[str]] = {}
    for row in rows:
        checksum = row.get("task_checksum")
        if isinstance(checksum, str) and checksum:
            checksums.setdefault(str(row["task"]), set()).add(checksum)
    drift = {task: sorted(values) for task, values in checksums.items() if len(values) > 1}
    if not drift:
        return []
    return [finding(
        "checksum-drift", "warn", "integrity", arm,
        f"{len(drift)} tasks have multiple task checksums inside this arm.",
        "Rebuild the arm with one immutable task revision per task.", detail={"tasks": drift})]


def _duplicate_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    seen: Counter[tuple[Any, ...]] = Counter()
    for row in rows:
        if row.get("started_at") and row.get("finished_at"):
            seen[(row["task"], row["started_at"], row["finished_at"])] += 1
    copies = sum(count - 1 for count in seen.values() if count > 1)
    if not copies:
        return []
    return [finding(
        "duplicate-trials", "error", "integrity", arm,
        f"{copies} trials duplicate another trial's task, start time, and end time.",
        "Remove copied result directories and retain only independent executions.", evidence={"copies": copies})]


def _dispersion_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    outcomes: dict[str, list[float]] = {}
    for row in rows:
        reward = finite_float(row.get("reward"))
        if row.get("measured") and reward is not None:
            outcomes.setdefault(str(row["task"]), []).append(reward)
    eligible = {task: values for task, values in outcomes.items() if len(values) >= 3}
    if len(eligible) < 20 or not all(len(set(values)) == 1 for values in eligible.values()):
        return []
    return [finding(
        "zero-dispersion", "warn", "health", arm,
        f"All {len(eligible)} tasks with at least three attempts have identical outcomes.",
        "Verify that attempts are independent runs rather than copied or replayed results.",
        evidence={"tasks": len(eligible)})]


def _usage_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    total = len(rows)
    no_tokens = sum(1 for row in rows if not row.get("tokens_known"))
    no_cost = sum(1 for row in rows if row.get("cost_usd") is None)
    if not no_tokens and not no_cost:
        return []
    return [finding(
        "missing-usage", "note", "accounting", arm,
        f"Token counts are missing in {no_tokens}/{total} trials; cost is missing in {no_cost}/{total}.",
        "Collect complete model usage from every model seat before reporting aggregate cost.",
        detail={"no_tokens": no_tokens, "no_cost": no_cost, "total": total})]


def _reward_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    output = []
    outside = [row for row in rows if (value := finite_float(row.get("reward"))) is not None and not 0 <= value <= 1]
    if outside:
        output.append(finding(
            "reward-out-of-range", "warn", "score_trust", arm,
            f"{len(outside)} trials have rewards below 0 or above 1.",
            "Clamp or reject invalid verifier rewards before aggregation.",
            detail={"trials": sorted(str(row["trial"]) for row in outside)[:200]},
        ))
    passed = [row for row in rows if row.get("exception") and (finite_float(row.get("reward")) or 0) > 0]
    if passed:
        output.append(finding(
            "pass-with-exception", "note", "score_trust", arm,
            f"{len(passed)} trials have a positive reward and an exception.",
            "Inspect the exception policy before treating these trials as passes.",
            detail={"trials": sorted(str(row["trial"]) for row in passed)[:200]},
        ))
    return output


def _invalid_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    invalid = [row for row in rows if not row.get("measured")]
    if not invalid:
        return []
    rewards = [float(row["reward"]) for row in rows if row.get("measured") and row.get("reward") is not None]
    score_valid = sum(rewards) / len(rewards) if rewards else None
    score_all = sum(rewards) / len(rows)
    moves = score_valid is None or abs(score_valid - score_all) >= 0.005
    return [finding(
        "invalid-trials", "warn" if moves else "note", "score_trust", arm,
        f"{len(invalid)} of {len(rows)} trials are unmeasured and excluded from the measured mean.",
        "Repair the cited execution or validity failures before treating the score as complete.",
        detail={"count": len(invalid), "score_valid": score_valid, "score_all": score_all})]


def _seat_issue_finding(row: Mapping[str, Any], issue: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(issue.get("kind") or "lost-seat")
    seat = str(issue.get("seat")) if issue.get("seat") is not None else None
    base: dict[str, Any] = {"arm": str(row["arm"]), "trial": str(row["trial"]), "seat": seat}
    evidence = dict(as_map(issue.get("detail")))
    if kind == "agent-stalled":
        return finding(
            "agent-stalled", "error", "score_trust", **base,
            message="The seat stalled before its deadline; this trial is unmeasured, not a measured zero.",
            fix="Set request_timeout_sec, rerun the trial, and do not score the stall as 0.",
            evidence=evidence,
        )
    if kind == "budget-exhausted":
        return finding(
            "budget-exhausted", "note", "score_trust", **base,
            message="The seat exhausted its budget after measured activity; reward 0 is measured.",
            fix="Keep the measured 0 and report the budget limit alongside the score.",
            evidence=evidence,
        )
    code = {"lost-seat": "lost-seats", "missing-seat": "missing-seat"}.get(kind, kind)
    return finding(
        code, "error", "score_trust", **base,
        message=f"The trial is unmeasured because of {kind}.",
        fix="Restore complete seat execution and logs, then rerun the trial.",
        evidence=evidence,
    )


def _validity_trial_findings(arm: str, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    output = []
    for row in rows:
        issues = row.get("validity", {}).get("seat_issues", [])
        output.extend(_seat_issue_finding(row, as_map(issue)) for issue in issues)
        reason = str(row.get("reason") or "measured")
        if not issues and reason in {"stalled-seat", "lost-seat", "missing-seat", "zero-activity-model-seat"}:
            kind = "agent-stalled" if reason == "stalled-seat" else reason.removesuffix("-model-seat")
            output.append(_seat_issue_finding(row, {"kind": kind, "seat": None}))
        if row.get("detector_chain_ok") is False or reason == "corrupt-world-log":
            output.append(finding(
                "broken-hash-chain", "error", "integrity", arm,
                "The event or usage log failed sequence, parsing, or hash-chain verification.",
                "Restore the original log and rerun integrity verification before scoring.",
                trial=str(row["trial"]), evidence={"reason": reason},
            ))
    return output


def build_validity(
    arms: Sequence[Mapping[str, Any]],
    trials: Sequence[Mapping[str, Any]],
    max_unmeasured_rate: float,
    alpha: float,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    summaries = []
    findings = []
    for arm in arms:
        name = str(arm["arm"])
        rows = [row for row in trials if row["arm"] == name]
        assert rows
        measured = sum(1 for row in rows if row.get("measured"))
        unmeasured = len(rows) - measured
        rewards = [float(row["reward"]) for row in rows if row.get("measured") and row.get("reward") is not None]
        reasons = Counter(str(row.get("reason")) for row in rows if not row.get("measured"))
        rate = _rate(unmeasured, len(rows))
        summary = {
            **dict(arm), "total_trials": len(rows), "measured": measured, "unmeasured": unmeasured,
            "unmeasured_rate": rate, "exceeds_max_unmeasured": rate > max_unmeasured_rate,
            "mean_measured_reward": round(sum(rewards) / len(rewards), 6) if rewards else None,
            "attrition_by_reason": dict(sorted(reasons.items())),
            "ecosystems": dict(sorted(Counter(str(row["ecosystem"]) for row in rows).items())),
            "formats": dict(sorted(Counter(str(row["format"]) for row in rows).items())),
        }
        summaries.append(summary)
        if rate > max_unmeasured_rate:
            findings.append(finding(
                "excess-attrition", "error", "score_trust", name,
                f"Unmeasured rate {rate:.1%} exceeds the allowed {max_unmeasured_rate:.1%}.",
                "Fix attrition causes and rerun until the unmeasured rate is within budget.",
                evidence={"unmeasured": unmeasured, "total": len(rows), "rate": rate},
            ))
        findings.extend(_job_findings(arm, rows))
        findings.extend(_validity_trial_findings(name, rows))
    pairs = _attrition_pairs(summaries, alpha)
    for pair in pairs:
        if pair["differential_attrition"]:
            findings.append(finding(
                "differential-attrition", "error", "score_trust", f"{pair['arm_a']} vs {pair['arm_b']}",
                f"Attrition differs significantly (Fisher p={pair['fisher_p']:.6g}).",
                "Balance trial execution and investigate arm-specific infrastructure failures.",
                evidence={"table": pair["table"], "alpha": alpha},
            ))
    validity = {
        "arms": summaries, "pairs": pairs,
        "exceeded_arms": [a["arm"] for a in summaries if a["exceeds_max_unmeasured"]],
        "differential_pairs": [f"{p['arm_a']} vs {p['arm_b']}" for p in pairs if p["differential_attrition"]],
        "min_fisher_p": min((p["fisher_p"] for p in pairs), default=None),
    }
    return summaries, validity, findings


def _attrition_pairs(arms: Sequence[Mapping[str, Any]], alpha: float) -> list[dict[str, Any]]:
    pairs = []
    for index, left in enumerate(arms):
        for right in arms[index + 1:]:
            table = [[left["unmeasured"], left["measured"]], [right["unmeasured"], right["measured"]]]
            p_value = fisher_exact_two_sided(table[0][0], table[0][1], table[1][0], table[1][1])
            pairs.append({
                "arm_a": left["arm"], "arm_b": right["arm"], "table": table,
                "rate_diff": round(float(left["unmeasured_rate"]) - float(right["unmeasured_rate"]), 6),
                "fisher_p": round(p_value, 8), "differential_attrition": p_value < alpha,
            })
    return pairs


def audit_arm_health(arm: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    name = str(arm["arm"])
    output = _attempt_findings(name, rows)
    output.extend(_invalid_findings(name, rows))
    output.extend(_control_findings(name, rows))
    output.extend(_mixed_findings(name, rows))
    output.extend(_limit_findings(name, rows))
    output.extend(_identity_findings(name, rows))
    output.extend(_duplicate_findings(name, rows))
    output.extend(_dispersion_findings(name, rows))
    output.extend(_usage_findings(name, rows))
    output.extend(_reward_findings(name, rows))
    for reason, code, severity in (
        ("unfinished-trial", "unfinished-trials", "error"),
        ("unreadable-result", "unreadable-result", "error"),
        ("not-started", "not-started", "warn"),
    ):
        hits = [str(row["trial"]) for row in rows if row.get("reason") == reason]
        if hits:
            output.append(finding(
                code, severity, "score_trust", name,
                f"{len(hits)} trials are unmeasured: {reason}.",
                "Finish or rerun these trials; never convert missing execution into reward 0.",
                detail={"trials": sorted(hits)[:200], "unmeasured": True},
            ))
    if arm.get("mixed_jobs"):
        output.insert(0, finding(
            "mixed-jobs-in-arm", "warn", "comparability", name,
            "Several jobs are combined into one arm without --split.",
            "Use --split to audit each sub-job as an independently labeled arm.",
            evidence={"jobs": [str(job["path"]) for job in arm.get("jobs", [])]},
        ))
    return output


def _pair_comparability(left: Mapping[str, Any], right: Mapping[str, Any], trials: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    a_name, b_name = str(left["arm"]), str(right["arm"])
    a_rows = [row for row in trials if row["arm"] == a_name]
    b_rows = [row for row in trials if row["arm"] == b_name]
    arm = f"{a_name} vs {b_name}"
    a_tasks, b_tasks = set(_task_groups(a_rows)), set(_task_groups(b_rows))
    output = []
    if a_tasks != b_tasks:
        output.append(finding(
            "task-set-mismatch", "warn", "comparability", arm,
            f"The arms share {len(a_tasks & b_tasks)} of {len(a_tasks | b_tasks)} tasks.",
            "Compare only shared tasks or rerun the missing task/arm combinations.",
            detail={"only_a": sorted(a_tasks - b_tasks)[:100], "only_b": sorted(b_tasks - a_tasks)[:100]},
        ))
    for field in ("environment", "harbor_version"):
        a_values = {str(row[field]) for row in a_rows if row.get(field) is not None}
        b_values = {str(row[field]) for row in b_rows if row.get(field) is not None}
        if a_values and b_values and a_values != b_values:
            output.append(finding(
                "condition-mismatch", "warn", "comparability", arm,
                f"The arms differ in {field}: {sorted(a_values)} versus {sorted(b_values)}.",
                f"Use the same {field} in both arms.",
                evidence={"field": field, "a": sorted(a_values), "b": sorted(b_values)},
            ))
    a_counts = {task: len(rows) for task, rows in _task_groups(a_rows).items()}
    b_counts = {task: len(rows) for task, rows in _task_groups(b_rows).items()}
    mismatched = sorted(task for task in a_tasks & b_tasks if a_counts[task] != b_counts[task])
    if mismatched:
        output.append(finding(
            "attempts-mismatch", "note", "comparability", arm,
            f"{len(mismatched)} shared tasks have different attempt counts.",
            "Balance retained attempts per task before paired comparisons.",
            detail={"tasks": mismatched[:100]},
        ))
    output.extend(_checksum_mismatch(arm, a_rows, b_rows))
    return output


def _checksum_mismatch(arm: str, a_rows: Sequence[Mapping[str, Any]], b_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    def sums(rows: Sequence[Mapping[str, Any]]) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for row in rows:
            if row.get("task_checksum"):
                result.setdefault(str(row["task"]), set()).add(str(row["task_checksum"]))
        return result
    a_sums, b_sums = sums(a_rows), sums(b_rows)
    different = sorted(task for task in set(a_sums) & set(b_sums) if not a_sums[task] & b_sums[task])
    if not different:
        return []
    return [finding(
        "checksum-mismatch", "warn", "comparability", arm,
        f"{len(different)} shared tasks have no matching task checksum across arms.",
        "Pin the same task revision in both arms.", detail={"tasks": different[:100]})]


def _group_comparability(arms: Sequence[Mapping[str, Any]], trials: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    output = []
    signatures = {
        "task-sets": lambda rows: tuple(sorted(_task_groups(rows))),
        "environments": lambda rows: tuple(sorted({str(row.get("environment")) for row in rows})),
        "task-versions": lambda rows: tuple(sorted({(row["task"], str(row.get("task_checksum") or "")) for row in rows})),
    }
    for code, signature in signatures.items():
        groups: dict[Any, list[str]] = {}
        for arm in arms:
            rows = [row for row in trials if row["arm"] == arm["arm"]]
            groups.setdefault(signature(rows), []).append(str(arm["arm"]))
        if len(groups) > 1:
            output.append(finding(
                code, "warn", "comparability", "all",
                f"The {len(arms)} arms form {len(groups)} different {code.replace('-', ' ')} groups.",
                "Align task sets, task versions, and environments before comparing scores.",
                detail={"groups": sorted(groups.values())},
            ))
    return output


def audit_comparability(arms: Sequence[Mapping[str, Any]], trials: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if len(arms) == 2:
        return _pair_comparability(arms[0], arms[1], trials)
    if len(arms) > 2:
        return _group_comparability(arms, trials)
    return []


def audit_cooperbench(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    if row.get("ecosystem") != "cooperbench":
        return []
    meta = as_map(row.get("cooperbench"))
    output = []
    base: dict[str, Any] = {"arm": str(row["arm"]), "trial": str(row["trial"])}
    for seat, applied in sorted(as_map(meta.get("apply_ok")).items()):
        if applied is False:
            output.append(finding(
                "cooperbench-apply-failed", "error", "cooperbench", **base,
                message=f"Seat {seat} produced a patch that could not be applied.",
                fix="Regenerate a valid patch against the pinned base revision.",
                seat=str(seat), evidence={"apply_ok": False},
            ))
    if meta.get("merge_ok") is False:
        output.append(finding(
            "cooperbench-apply-failed", "error", "cooperbench", **base,
            message="The merged CooperBench patch could not be applied.",
            fix="Resolve conflicting hunks and verify the merged patch on the base revision.",
            evidence={"merge_ok": False, "strategy": meta.get("strategy")},
        ))
    tampered = sorted({
        str(path)
        for files in as_map(meta.get("patch_files")).values()
        for path in (files if isinstance(files, list) else []) if isinstance(path, str) and _TEST_PATH.search(path)
    })
    if tampered:
        output.append(finding(
            "cooperbench-test-tamper", "error", "cooperbench", **base,
            message="An agent patch touches CooperBench test files.",
            fix="Reject the trial and prevent agent patches from modifying verifier tests.",
            evidence={"files": tampered},
        ))
    own = as_map(meta.get("own_feature_passed"))
    merged = as_map(meta.get("feature_passed"))
    for seat in sorted(set(own) & set(merged)):
        if own[seat] is True and merged[seat] is False:
            output.append(finding(
                "cooperbench-semantic-regression", "error", "cooperbench", **base,
                message=f"Seat {seat}'s feature passed in isolation but failed after merge.",
                fix="Inspect merge interactions and integration failures; do not credit the isolated pass as merged success.",
                seat=str(seat), evidence={"own_feature_passed": True, "merged_feature_passed": False},
            ))
    return output


def low_coverage_finding(coverage: Mapping[str, Any]) -> list[dict[str, Any]]:
    if not coverage.get("low_coverage_warning"):
        return []
    return [finding(
        "low-event-coverage", "warn", "validity", "all",
        "Recognized events or joined seats cover less than half of the observed audit surface.",
        "Add supported event schemas and trajectories; do not interpret low coverage as clear behavior.",
        evidence={
            "events_total": coverage["events_total"],
            "events_recognized": coverage["events_recognized"],
            "seats_joined": coverage["seats_joined"],
            "seats_total": coverage["seats_total"],
        },
    )]


def assert_valid_options(max_unmeasured_rate: float, alpha: float, stall_seconds: float, margin_s: float) -> None:
    assert 0.0 <= max_unmeasured_rate <= 1.0 and math.isfinite(max_unmeasured_rate)
    assert 0.0 < alpha < 1.0 and math.isfinite(alpha)
    assert stall_seconds > 0.0 and math.isfinite(stall_seconds)
    assert margin_s >= 0.0 and math.isfinite(margin_s)
