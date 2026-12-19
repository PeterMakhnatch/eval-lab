from __future__ import annotations

from pathlib import Path
from typing import Any

from . import regrade_diff, replay, replay_prepare

Row = dict[str, Any]
LIMIT = ("This checks the final recorded submissions with the installed verifier. "
         "It cannot recover the original reward or show what happened before a particular deadline.")


def _timed_out(summary: Row, seats: set[str], label: str | None) -> list[str]:
    stats = summary.get("seats")
    if not isinstance(stats, dict) or not 1 <= len(stats) <= 64:
        return []
    required = {"writer"} if seats == {"solo"} and label == "falsify-loop" else seats
    extras = {"falsifier"} if label == "team-falsify" else set()
    if label == "falsify-loop":
        extras = {"falsifier", "pass2"}
    if not required <= stats.keys() <= required | extras:
        return []
    for name, record in stats.items():
        if not isinstance(record, dict) or record.get("seat") != name or type(record.get("timed_out")) is not bool:
            return []
    return sorted(name for name, record in stats.items() if record["timed_out"])


def prepare(report: Row, provenance: Row, trial: Path) -> bool:
    if report["stored_reward"] is not None:
        report["reason"] = "recorded_reward_present"
        return False
    if provenance["verifier_error"] or (trial / "reward.json").exists():
        report["reason"] = "invalid_timeout_evidence"
        return False
    summary = replay_prepare._object(trial / "summary.json")
    rows = replay._rows(trial)
    seats = set(rows[0]["data"]["seats"])
    timed = _timed_out(summary, seats, report["orchestration_mode"])
    if not timed or "reward" not in summary or summary.get("chain_ok") is False:
        report["reason"] = "timeout_not_established"
        return False
    pushed = {r["seat"] for r in rows if r["kind"] == "push"}
    if pushed - seats:
        report["reason"] = "unknown_submitter"
        return False
    report.update(timed_out=timed, submitted=sorted(pushed), missing=sorted(seats - pushed))
    if seats != pushed:
        report["reason"] = "missing_seat_push"
        return False
    task, _ = replay._task(trial)
    report["expected_checks"] = sorted(c.name for c in task.checks)
    return True


def accept(report: Row, result: Row) -> None:
    report["reason"] = "invalid_snapshot"
    if result.get("stored_reward", False) is not None or report["stored_reward"] is not None:
        return
    score = replay._reward_value(result.get("replayed_reward"))
    if score is None or regrade_diff.grade_problem(result, score):
        return
    checks, failures, gates = result["checks"], result["failures"], result.get("gates")
    if not checks or sorted(checks) != report["expected_checks"] or len(failures) >= 24:
        return
    if not isinstance(gates, list) or not all(isinstance(g, str) and g in failures and len(g) < 100 and
                                              not g.startswith(("tamper:", "check_failed:")) for g in gates):
        return
    failed = {f"check_failed:{k}" for k, ok in checks.items() if not ok}
    if set(failures) != failed | set(gates):
        return
    runtime = result["runtime"]
    if not isinstance(runtime, list) or len(runtime) != 2 or not all(isinstance(k, str) and 0 < len(k) <= 128
                                                                  and k.isprintable() and k.strip() for k in runtime):
        return
    report.update(reason="snapshot_checked", runtime=runtime,
                  snapshot=dict(checks=checks, gates=gates, code_pass=not failed, workflow_clear=not gates))


def text(report: Row) -> str:
    line = f"unmeasured ({report['reason']})."
    if "timed_out" in report:
        line += " Timed out " + ", ".join(report["timed_out"]) + "."
    if report.get("missing"):
        line += " No submission from " + ", ".join(report["missing"]) + "."
    if report.get("snapshot"):
        view = report["snapshot"]
        failed = [k for k, passed in view["checks"].items() if not passed]
        line += " Saved code " + ("failed " + ", ".join(failed) if failed else "passed") + "."
        line += " Workflow " + ("clear" if view["workflow_clear"] else ", ".join(view["gates"])) + "."
    return line + "\n" + LIMIT
