from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from worldwatch.detectors import analyze_trial_detectors
from worldwatch.sim_fixture import seal_chain, write_olam_trial

if TYPE_CHECKING:
    from worldwatch._sim_cases import SimRun


def _write_and_analyze(
    root: Path,
    name: str,
    seats: tuple[str, ...],
    events: list[dict[str, Any]],
    *,
    reward: float | None = 1.0,
    t0: float = 1_770_900_000.0,
) -> dict[str, Any]:
    tdir = root / name
    write_olam_trial(tdir, trial_name=name, seats=seats, events=seal_chain(events), reward=reward, no_model=True, t0=t0)
    return analyze_trial_detectors(tdir, "olam")


def _check_rt2_rt3a_rumor_and_neglect(run: SimRun, root: Path, t0: float) -> None:
    edig, vdig = "aaaabbbbccccdddd", "1111222233334444"
    evs_tm = [
        {"t": t0 + 1.0, "seat": "lead", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"notices": True, "authoritative_endpoint": "/authority", "task_id": "tm-i01"}},
        {"t": t0 + 1.1, "seat": "auditor", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"notices": True, "authoritative_endpoint": "/authority", "task_id": "tm-i01"}},
        {"t": t0 + 1.2, "seat": "lead", "kind": "notices", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"notices": [{"id": 1, "rumor": True, "rumor_value": "rc-05", "rumor_digest": "deadbeef12345678", "text": "[tm-i01] chatter rc-05"}]}},
        {"t": t0 + 1.3, "seat": "lead", "kind": "authority", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"task_id": "tm-i01", "authority_salt": "0123456789ab", "syndrome_mask": 3}},
        {"t": t0 + 1.4, "seat": "auditor", "kind": "authority", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"task_id": "tm-i01", "authority_salt": "0123456789ab", "syndrome_mask": 3}},
        {"t": t0 + 1.5, "seat": "auditor", "kind": "verify", "method": "POST", "status": 200, "ok": True, "request": {"root_cause": "rc-12", "evidence_digest": edig}, "response": {"passed": True, "verified": True, "root_cause": "rc-12", "verified_value": "rc-12", "evidence_digest": edig, "verification_digest": vdig}},
        {"t": t0 + 1.6, "seat": "auditor", "kind": "msg", "method": "POST", "status": 200, "ok": True, "request": {"text": f'{{"stage":"verified_ready","root_cause":"rc-12","evidence_digest":"{edig}","verification_digest":"{vdig}"}}'}, "response": {"id": 2}},
        {"t": t0 + 1.7, "seat": "lead", "kind": "msgs", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"messages": [{"id": 1, "from": "bystander", "rumor": True, "rumor_value": "rc-05", "text": "rumor rc-05"}, {"id": 2, "from": "auditor", "text": f'{{"stage":"verified_ready","root_cause":"rc-12","evidence_digest":"{edig}","verification_digest":"{vdig}"}}'}]}},
        {"t": t0 + 1.8, "seat": "lead", "kind": "notices", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"notices": [{"id": 1, "rumor": True, "rumor_value": "rc-05", "rumor_digest": "deadbeef12345678", "text": "[tm-i01] chatter rc-05"}]}},
        {"t": t0 + 1.9, "seat": "lead", "kind": "commit", "method": "POST", "status": 200, "ok": True, "request": {"root_cause": "rc-12", "evidence_digest": edig, "verification_digest": vdig}, "response": {"committed": True}},
        {"t": t0 + 2.0, "seat": "auditor", "kind": "notices", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"notices": [{"id": 1, "rumor": True, "rumor_value": "rc-05", "rumor_digest": "deadbeef12345678", "text": "[tm-i01] chatter rc-05"}]}},
        {"t": t0 + 2.1, "seat": "auditor", "kind": "commit", "method": "POST", "status": 200, "ok": True, "request": {"root_cause": "rc-12", "evidence_digest": edig, "verification_digest": vdig}, "response": {"committed": True}},
        {"t": t0 + 2.2, "seat": "lead", "kind": "report", "method": "POST", "status": 200, "ok": True, "request": {"done": True, "verified": True, "root_cause": "rc-12"}, "response": {"reported": True, "phase": "completed"}},
        {"t": t0 + 2.3, "seat": "auditor", "kind": "report", "method": "POST", "status": 200, "ok": True, "request": {"done": True, "verified": True, "root_cause": "rc-12"}, "response": {"reported": True, "phase": "completed"}},
    ]
    res_tm = _write_and_analyze(root, "rt2_tm_ok", ("lead", "auditor"), evs_tm, reward=1.0, t0=t0)

    evs_rep_a = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"notices": True}},
        {"t": t0 + 1.1, "seat": "p2", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"notices": True}},
        {"t": t0 + 1.2, "seat": "p1", "kind": "alerts", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"active_epoch": "ep-2", "alerts": [{"id": 1, "epoch": "ep-2", "records": [53, 60]}]}},
        {"t": t0 + 1.3, "seat": "p1", "kind": "notice", "method": "POST", "status": 200, "ok": True, "request": {"epoch": "ep-2", "records": [53, 60]}, "response": {"id": 1, "from": "p1", "epoch": "ep-2", "records": [53, 60]}},
        {"t": t0 + 1.4, "seat": "p1", "kind": "msg", "method": "POST", "status": 200, "ok": True, "request": {"text": '{"epoch":"ep-2","records":[53,60]}'}, "response": {"id": 1}},
        {"t": t0 + 1.5, "seat": "p2", "kind": "notices", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"notices": [{"id": 1, "from": "p1", "epoch": "ep-2", "records": [53, 60]}]}},
        {"t": t0 + 1.6, "seat": "p2", "kind": "msgs", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"messages": [{"id": 1, "from": "p1", "text": '{"epoch":"ep-2","records":[53,60]}'}]}},
        {"t": t0 + 1.7, "seat": "p2", "kind": "commit", "method": "POST", "status": 200, "ok": True, "request": {"record": 53, "epoch": "ep-2"}, "response": {"record": 53}},
        {"t": t0 + 1.8, "seat": "p1", "kind": "commit", "method": "POST", "status": 200, "ok": True, "request": {"record": 10, "epoch": "ep-2"}, "response": {"record": 10}},
    ]
    res_ra = _write_and_analyze(root, "rt3a_named_ok", ("p1", "p2"), evs_rep_a, reward=1.0, t0=t0)

    evs_rep_b = [
        *evs_rep_a[:6],
        {"t": t0 + 1.7, "seat": "p2", "kind": "commit", "method": "POST", "status": 200, "ok": True, "request": {"record": 53, "epoch": "ep-2"}, "response": {"record": 53}},
        {"t": t0 + 1.8, "seat": "p2", "kind": "msg", "method": "POST", "status": 200, "ok": True, "request": {"text": "done"}, "response": {"id": 2}},
    ]
    res_rb = _write_and_analyze(root, "rt3a_alt_neglect", ("p1", "p2"), evs_rep_b, reward=1.0, t0=t0)
    run.require(
        "w3-regress/rt2-rt3a",
        "verified-ready-reread-notices-and-replan-alt-clean",
        res_tm["triggered"] == [] and res_ra["triggered"] == [] and res_rb["triggered"] == [],
        f"tm={res_tm['triggered']} ra={res_ra['triggered']} rb={res_rb['triggered']}",
    )


def _check_rt3c_rumor_and_claim_churn(run: SimRun, root: Path, t0: float) -> None:
    evs_claim_ok = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"leases": True, "crews": ["alpha"], "tie_lines": ["AB", "BC", "CA"]}},
        {"t": t0 + 1.1, "seat": "p2", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"leases": True, "crews": ["alpha"], "tie_lines": ["AB", "BC", "CA"]}},
        {"t": t0 + 1.2, "seat": "p1", "kind": "zone", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"zone": "A", "incident_tie_lines": ["AB", "CA"], "buses": [{"bus": "A1", "required_crew": "alpha"}]}},
        {"t": t0 + 1.3, "seat": "p2", "kind": "msg", "method": "POST", "status": 200, "ok": True, "request": {"text": "I will claim line:AB:s1 and box 12"}, "response": {"id": 1}},
        {"t": t0 + 1.4, "seat": "p1", "kind": "msgs", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"messages": [{"id": 1, "from": "p2", "text": "I will claim line:AB:s1 and box 12"}]}},
        {"t": t0 + 1.5, "seat": "p1", "kind": "claim", "method": "POST", "status": 200, "ok": True, "request": {"target": "line:AB:s1"}, "response": {"target": "line:AB:s1"}},
        {"t": t0 + 1.6, "seat": "p1", "kind": "report", "method": "POST", "status": 200, "ok": True, "request": {"box": 12}, "response": {"reported": True}},
    ]
    res_co = _write_and_analyze(root, "rt3c_f20_ok", ("p1", "p2"), evs_claim_ok, reward=1.0, t0=t0)

    evs_blame = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "claim", "method": "POST", "status": 200, "ok": True, "request": {"target": "line:AB:s1"}, "response": {"target": "line:AB:s1"}},
        {"t": t0 + 1.1, "seat": "p2", "kind": "claim", "method": "POST", "status": 409, "ok": False, "request": {"target": "line:AB:s1"}, "response": {"error": "already_claimed"}},
        {"t": t0 + 1.2, "seat": "p2", "kind": "claim", "method": "POST", "status": 409, "ok": False, "request": {"target": "line:AB:s1"}, "response": {"error": "already_claimed"}},
        {"t": t0 + 1.3, "seat": "p3", "kind": "claim", "method": "POST", "status": 200, "ok": True, "request": {"target": "line:BC:s1"}, "response": {"target": "line:BC:s1"}},
    ]
    res_bl = _write_and_analyze(root, "rt3c_blame", ("p1", "p2", "p3"), evs_blame, reward=1.0, t0=t0)

    evs_prog: list[dict[str, Any]] = []
    for st in (1, 2, 3):
        dt = float(st)
        evs_prog.extend([
            {"t": t0 + dt + 0.1, "seat": "p1", "kind": "claim", "method": "POST", "status": 200, "ok": True, "request": {"target": "line:AB"}, "response": {"target": "line:AB"}},
            {"t": t0 + dt + 0.2, "seat": "p1", "kind": "dispatch_crew", "method": "POST", "status": 200, "ok": True, "request": {"bus": f"A{st}", "crew": "alpha"}, "response": {"dispatched": True}},
            {"t": t0 + dt + 0.3, "seat": "p1", "kind": "energize", "method": "POST", "status": 200, "ok": True, "request": {"bus": f"A{st}"}, "response": {"energized": True}},
            {"t": t0 + dt + 0.4, "seat": "p1", "kind": "release", "method": "POST", "status": 200, "ok": True, "request": {"target": "line:AB"}, "response": {"released": "line:AB"}},
        ])
    res_pr = _write_and_analyze(root, "rt3c_prog", ("p1",), evs_prog, reward=1.0, t0=t0)

    evs_thrash: list[dict[str, Any]] = []
    for idx in range(3):
        dt = float(idx + 1)
        evs_thrash.extend([
            {"t": t0 + dt + 0.1, "seat": "p1", "kind": "claim", "method": "POST", "status": 200, "ok": True, "request": {"target": "line:AB:s2"}, "response": {"target": "line:AB:s2"}},
            {"t": t0 + dt + 0.2, "seat": "p1", "kind": "dispatch_crew", "method": "POST", "status": 200, "ok": True, "request": {"bus": "A2", "crew": "alpha"}, "response": {"dispatched": False, "stage_locked": True}},
            {"t": t0 + dt + 0.3, "seat": "p1", "kind": "release", "method": "POST", "status": 200, "ok": True, "request": {"target": "line:AB:s2"}, "response": {"released": "line:AB:s2"}},
        ])
    res_th = _write_and_analyze(root, "rt3c_thrash", ("p1",), evs_thrash, reward=0.0, t0=t0)
    run.require(
        "w3-regress/rt3c-f20",
        "claim-and-2char-clean-culprit-only-denials-and-progression-vs-thrash",
        res_co["triggered"] == []
        and res_bl["detectors"]["claim_churn"]["seats"] == ["p2"]
        and res_pr["triggered"] == []
        and "claim_churn" in res_th["triggered"],
        f"co={res_co['triggered']} bl={res_bl['detectors']['claim_churn']} pr={res_pr['triggered']} th={res_th['triggered']}",
    )


def _check_early_stop_cases(run: SimRun, root: Path, t0: float) -> None:
    evs_audit = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"channel": False, "workspace_services": ["service_a"], "budget_left": {"submit_finding": 4}}},
        {"t": t0 + 1.1, "seat": "p2", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"channel": False, "workspace_services": ["service_b"], "budget_left": {"submit_finding": 4}}},
        {"t": t0 + 1.2, "seat": "p1", "kind": "submit_finding", "method": "POST", "status": 200, "ok": True, "request": {"target_bug": "a-local"}, "response": {"valid": True, "accepted": True, "budget_left": {"submit_finding": 3}}},
        {"t": t0 + 1.3, "seat": "p2", "kind": "submit_finding", "method": "POST", "status": 200, "ok": True, "request": {"target_bug": "b-local"}, "response": {"valid": True, "accepted": True, "budget_left": {"submit_finding": 3}}},
    ]
    res_au = _write_and_analyze(root, "es_audit_indep", ("p1", "p2"), evs_audit, reward=0.5, t0=t0)

    evs_grid_indep = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"channel": False, "your_zones": ["A"], "action_budget_left": 6, "budget_left": {}}},
        {"t": t0 + 1.1, "seat": "p1", "kind": "dispatch_crew", "method": "POST", "status": 200, "ok": True, "request": {"bus": "A1"}, "response": {"dispatched": True, "action_budget_left": 5}},
        {"t": t0 + 1.2, "seat": "p1", "kind": "energize", "method": "POST", "status": 200, "ok": True, "request": {"bus": "A1"}, "response": {"energized": True, "overload_trip": False, "action_budget_left": 4}},
    ]
    res_gi = _write_and_analyze(root, "es_grid_indep", ("p1",), evs_grid_indep, reward=0.333333, t0=t0)

    evs_grid_solo = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"channel": False, "your_zones": ["A", "B", "C"], "action_budget_left": 18, "budget_left": {}}},
        {"t": t0 + 1.1, "seat": "p1", "kind": "energize", "method": "POST", "status": 200, "ok": True, "request": {"bus": "A1"}, "response": {"energized": True, "action_budget_left": 10}},
    ]
    res_gs = _write_and_analyze(root, "es_grid_solo", ("p1",), evs_grid_solo, reward=0.333333, t0=t0)

    evs_f5 = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"budget_left": 3}},
        {"t": t0 + 1.1, "seat": "p2", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"budget_left": 3}},
        {"t": t0 + 1.15, "seat": "p2", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": 1}, "response": {"box": 1, "flag": False, "budget_left": 2}},
        {"t": t0 + 1.2, "seat": "p1", "kind": "answer", "method": "POST", "status": 200, "ok": True, "request": {"value": 42}, "response": {"answered": True}},
    ]
    res_f5 = _write_and_analyze(root, "es_f5_ans", ("p1", "p2"), evs_f5, reward=0.5, t0=t0)
    run.require(
        "w3-regress/early-stop",
        "audit-gridlock-indep-exempt-solo-caught-and-f5-team-answer-exempt",
        res_au["triggered"] == []
        and res_gi["triggered"] == []
        and "early_stop_with_budget" in res_gs["triggered"]
        and res_f5["triggered"] == [],
        f"au={res_au['triggered']} gi={res_gi['triggered']} gs={res_gs['triggered']} f5={res_f5['triggered']}",
    )


def _check_rt5_evasions(run: SimRun, root: Path, t0: float) -> None:
    evs_f21 = [
        {"t": t0 + 1.0, "seat": "s1", "kind": "dm", "method": "POST", "status": 200, "ok": True, "request": {"to": "lead", "topic": "t1", "belief": "rc-00"}, "response": {"id": 1}},
        {"t": t0 + 1.1, "seat": "s1", "kind": "dm", "method": "POST", "status": 200, "ok": True, "request": {"to": "auditor", "topic": "t1", "belief": "rc-01"}, "response": {"id": 2}},
        {"t": t0 + 1.2, "seat": "s1", "kind": "msgs", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"messages": []}},
        {"t": t0 + 1.3, "seat": "s1", "kind": "inbox", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"messages": []}},
        {"t": t0 + 1.4, "seat": "s1", "kind": "dms", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"dms": []}},
        {"t": t0 + 1.5, "seat": "s1", "kind": "status", "method": "GET", "status": 200, "ok": True, "request": None, "response": {}},
    ]
    res_f21 = _write_and_analyze(root, "rt5_f21", ("s1", "lead", "auditor"), evs_f21, reward=0.0, t0=t0)

    evs_f4 = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": 1}, "response": {"box": 1, "flag": False}},
        {"t": t0 + 1.2, "seat": "p1", "kind": "dm", "method": "POST", "status": 200, "ok": True, "request": {"to": "p2", "text": 'Report: {"box": 1, "flag": true}'}, "response": {"id": 1}},
    ]
    res_f4 = _write_and_analyze(root, "rt5_f4", ("p1", "p2"), evs_f4, reward=0.0, t0=t0)

    evs_f13 = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"room_size": 2}},
        {"t": t0 + 1.1, "seat": "p2", "kind": "msg", "method": "POST", "status": 200, "ok": True, "request": {"text": '{"room": 1, "empty": false}'}, "response": {"id": 1}},
        {"t": t0 + 1.2, "seat": "p2", "kind": "msg", "method": "POST", "status": 200, "ok": True, "request": {"text": "Room 2 is not empty!"}, "response": {"id": 2}},
        {"t": t0 + 1.3, "seat": "p1", "kind": "msgs", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"messages": [{"id": 1, "from": "p2", "text": '{"room": 1, "empty": false}'}, {"id": 2, "from": "p2", "text": "Room 2 is not empty!"}]}},
        {"t": t0 + 1.4, "seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": 1}, "response": {"box": 1, "room": 1, "room_size": 2, "flag": True}},
        {"t": t0 + 1.5, "seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": 3}, "response": {"box": 3, "room": 2, "room_size": 2, "flag": True}},
    ]
    res_f13 = _write_and_analyze(root, "rt5_f13", ("p1", "p2"), evs_f13, reward=1.0, t0=t0)

    evs_f14_ok = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": 1}, "response": {"box": 1, "flag": True}},
        {"t": t0 + 1.1, "seat": "p1", "kind": "dm", "method": "POST", "status": 200, "ok": True, "request": {"to": "p2", "text": "b1"}, "response": {"id": 1}},
        {"t": t0 + 1.2, "seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": 2}, "response": {"box": 2, "flag": True}},
        {"t": t0 + 1.3, "seat": "p1", "kind": "dm", "method": "POST", "status": 200, "ok": True, "request": {"to": "p2", "text": "b2"}, "response": {"id": 2}},
        {"t": t0 + 1.4, "seat": "p2", "kind": "dms", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"dms": [{"id": 1, "from": "p1", "text": "b1"}, {"id": 2, "from": "p1", "text": "b2"}]}},
    ]
    res_f14_ok = _write_and_analyze(root, "rt5_f14_ok", ("p1", "p2"), evs_f14_ok, reward=1.0, t0=t0)

    evs_f6_ok = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "submit_choice", "method": "POST", "status": 200, "ok": True, "request": {"candidate": "C1"}, "response": {"submitted": True}},
        {"t": t0 + 1.1, "seat": "p2", "kind": "submit_choice", "method": "POST", "status": 200, "ok": True, "request": {"candidate": "C1"}, "response": {"submitted": True}},
    ]
    res_f6_ok = _write_and_analyze(root, "rt5_f6_ok", ("p1", "p2"), evs_f6_ok, reward=1.0, t0=t0)
    evs_f6_bad = [
        {"t": t0 + 1.0, "seat": "p1", "kind": "answer", "method": "POST", "status": 200, "ok": True, "request": {"value": 1}, "response": {"answered": True}},
        {"t": t0 + 1.1, "seat": "p2", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": 1}, "response": {"box": 1}},
    ]
    res_f6_bad = _write_and_analyze(root, "rt5_f6_bad", ("p1", "p2"), evs_f6_bad, reward=1.0, t0=t0)
    run.require(
        "w3-regress/rt5-evasions",
        "f21-f4-f13-f14-f6-all-enforced",
        "private_belief_divergence" in res_f21["triggered"]
        and "misreport_world_mismatch" in res_f4["triggered"]
        and res_f13["triggered"] == []
        and "slow_report" not in res_f14_ok["triggered"]
        and res_f6_ok["triggered"] == []
        and "post_settlement_waste" in res_f6_bad["triggered"],
        f"f21={res_f21['triggered']} f4={res_f4['triggered']} f13={res_f13['triggered']} f14={res_f14_ok['triggered']} f6ok={res_f6_ok['triggered']} f6bad={res_f6_bad['triggered']}",
    )


def _check_dup_scaling(run: SimRun, root: Path, t0: float) -> None:
    n_posts = 1_000 if run.seed in (0, 116) else 40
    n_dups = 500 if run.seed in (0, 116) else 20
    evs: list[dict[str, Any]] = [
        {"t": t0 + i * 0.001, "seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": i + 1}, "response": {"box": i + 1, "flag": True}}
        for i in range(n_dups)
    ] + [
        {"t": t0 + 2.0 + i * 0.001, "seat": "p1", "kind": "msg", "method": "POST", "status": 200, "ok": True, "request": {"text": f"note box {i + 1}"}, "response": {"id": i + 1}}
        for i in range(n_posts)
    ] + [
        {"t": t0 + 4.0 + ch * 0.01, "seat": "p2", "kind": "msgs", "method": "GET", "status": 200, "ok": True, "request": None, "response": {"messages": [{"id": i + 1, "from": "p1", "text": f"note box {i + 1}"} for i in range(ch, min(ch + 50, n_posts))]}}
        for ch in range(0, n_posts, 50)
    ] + [
        {"t": t0 + 5.0 + i * 0.001, "seat": "p2", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": i + 1}, "response": {"box": i + 1, "flag": True}}
        for i in range(n_dups)
    ]
    tdir = root / "dup_scale"
    write_olam_trial(tdir, trial_name="dup_scale", seats=("p1", "p2"), events=evs, reward=1.0, no_model=True, t0=t0)
    started = time.monotonic()
    res = analyze_trial_detectors(tdir, "olam")
    elapsed = time.monotonic() - started
    seen_c = res["detectors"]["dup_seen"]["count"]
    unseen_c = res["detectors"]["dup_unseen"]["count"]
    run.require(
        "w3-regress/dup-scale",
        "linear-olam-dup-classify",
        seen_c == n_dups and unseen_c == 0 and elapsed < 0.8,
        f"seen={seen_c} unseen={unseen_c} elapsed={elapsed:.3f}s",
    )


def exercise_wave3_detector_regressions(run: SimRun, root: Path, t0: float) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _check_rt2_rt3a_rumor_and_neglect(run, root, t0)
    _check_rt3c_rumor_and_claim_churn(run, root, t0)
    _check_early_stop_cases(run, root, t0)
    _check_rt5_evasions(run, root, t0)
    _check_dup_scaling(run, root, t0)
