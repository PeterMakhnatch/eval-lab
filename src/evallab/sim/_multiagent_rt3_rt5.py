from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any

from evallab.evidence._forensics_metrics import compute_duplicate_actions
from evallab.evidence._multiagent_io import read_jsonl_records, sanitize_json_value
from evallab.evidence._olam_muster_detail import verify_muster_hash_chain
from evallab.evidence.multiagent_adapter import (
    MemberRecord,
    MemberUsage,
    NormalizedMultiAgentTrial,
    discover_trial_dirs,
    read_multiagent_trial,
)
from evallab.evidence.seat_cda import _ctgt, analyze_normalized_trial_cda
from evallab.evidence.seat_task_lint import lint_task_dir
from evallab.evidence.seat_unified_bridge import analyze_unified_bridge, format_bridge_json
from evallab.evidence.world_events import NormalizedWorldEvent, WorldEventLog
from evallab.sim.engine import Simulation
from worldwatch.detectors import run_detectors


def _ev(
    seq: int,
    actor: str,
    kind: Any,
    target: str,
    raw_kind: str,
    *,
    ts: float | None = None,
    detail: dict[str, Any] | None = None,
    text: str | None = None,
    msg_id: str | None = None,
    fetched: list[str] | None = None,
    recipients: list[str] | None = None,
    ok: bool = True,
) -> NormalizedWorldEvent:
    return NormalizedWorldEvent(
        seq=seq,
        ts_epoch=ts if ts is not None else 1_770_000_000.0 + seq,
        actor=actor,
        kind=kind,
        raw_kind=raw_kind,
        target=target,
        visibility="public",
        text=text,
        msg_id=msg_id,
        recipients=recipients or [],
        fetched_msg_ids=fetched or [],
        source_format="olam_muster_world",
        accepted=ok,
        detail=detail or {},
    )


def _write_olam_trial_for_bridge(tdir: Path, name: str, reward: float, same_dir_name: str) -> None:
    (tdir / "seats" / "p1" / "agent").mkdir(parents=True, exist_ok=True)
    (tdir / "seats" / "p2" / "agent").mkdir(parents=True, exist_ok=True)
    (tdir / "verifier").mkdir(parents=True, exist_ok=True)
    evs = [
        {"seq": 1, "t": 1.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True},
        {"seq": 2, "t": 2.0, "seat": "p2", "kind": "rules", "method": "GET", "status": 200, "ok": True},
    ]
    (tdir / "verifier" / "events.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in evs), encoding="utf-8"
    )
    (tdir / "verifier" / "reward.json").write_text(
        json.dumps({"reward": reward}), encoding="utf-8"
    )
    (tdir / "result.json").write_text(
        json.dumps(
            {
                "trial_name": same_dir_name,
                "task_name": "shared_task",
                "seat_results": [
                    {"seat": "p1", "under_test": True, "agent_info": {"name": "oracle"}},
                    {"seat": "p2", "under_test": False, "agent_info": {"name": "oracle"}},
                ],
                "verifier_result": {"rewards": {"reward": reward}},
                "agent_result": {"metadata": {"seats": ["p1", "p2"], "instance": {}}},
            }
        ),
        encoding="utf-8",
    )


def _write_bespoke_crash_trial(tdir: Path) -> None:
    (tdir / "agent").mkdir(parents=True, exist_ok=True)
    (tdir / "verifier").mkdir(parents=True, exist_ok=True)
    (tdir / "config.json").write_text(
        json.dumps(
            {
                "trial_name": "hello-team__jwiwhRm",
                "environment": {"import_path": "harbor_multiagent.envs:TeamEnvironment"},
                "agent": {"import_path": "harbor_multiagent.agents:SoloAgent"},
            }
        ),
        encoding="utf-8",
    )


def _check_discovery_and_bespoke(sim: Simulation, root: Path) -> None:
    disc_root = root / "rt3b_disc"
    real_a = disc_root / "real_arm" / "t_live"
    _write_olam_trial_for_bridge(real_a, "t_live", 1.0, "t_live")
    _write_olam_trial_for_bridge(disc_root / "job.checkpoints" / "snap_1", "snap_1", 0.0, "snap_1")
    merged = disc_root / "merged"
    merged.mkdir(parents=True, exist_ok=True)
    os.symlink(real_a, merged / "t_live_link")
    os.symlink(disc_root / "missing_target", merged / "broken_link")
    os.symlink(disc_root, merged / "not_a_trial_link")
    found_disc, _, _ = discover_trial_dirs(disc_root)
    ww_disc = run_detectors(disc_root)["trials"]
    sim.require(
        len(found_disc) == 1 and len(ww_disc) == 1 and found_disc[0].resolve() == real_a.resolve(),
        "rt3b_checkpoints_and_symlink_parity",
    )
    crash_dir = root / "hello-team__jwiwhRm"
    _write_bespoke_crash_trial(crash_dir)
    norm_crash = read_multiagent_trial(crash_dir)
    sim.require(
        norm_crash.ecosystem == "bespoke_team",
        "rt3b_crashed_bespoke_classified_as_bespoke_team",
    )


def _check_bridge_join_and_sanitize(sim: Simulation, root: Path) -> None:
    b_root = root / "rt3b_bridge"
    t_root = root / "rt3b_tasks"
    wdir = t_root / "shared_task" / "environment" / "world"
    vdir = t_root / "shared_task" / "tests"
    wdir.mkdir(parents=True, exist_ok=True)
    vdir.mkdir(parents=True, exist_ok=True)
    (wdir / "instance.json").write_text("{}", encoding="utf-8")
    (vdir / "verify.py").write_text("def score(r, i):\n    return {'reward': 1.0}\n", encoding="utf-8")
    t1 = b_root / "arm1" / "dup_trial"
    t2 = b_root / "arm2" / "dup_trial"
    _write_olam_trial_for_bridge(t1, "dup_trial", 0.0, "dup_trial")
    _write_olam_trial_for_bridge(t2, "dup_trial", 1.0, "dup_trial")
    rep = analyze_unified_bridge(b_root, task_root=t_root, include_regrade=True)
    by_dir = {Path(tr.trial_dir).resolve(): tr for tr in rep.trials}
    tr1 = by_dir.get(t1.resolve())
    tr2 = by_dir.get(t2.resolve())
    js = format_bridge_json(rep)
    big = {"items": [{"k": i, "v": float("nan") if i == 0 else i} for i in range(60_000)]}
    san = sanitize_json_value(big, max_nodes=250_000, strict_cap=True)
    sim.require(
        len(rep.trials) == 2
        and tr1 is not None
        and tr2 is not None
        and tr1.reward == 0.0
        and tr2.reward == 1.0
        and (tr1.muster_regrade or {}).get("status") == "mismatch"
        and (tr2.muster_regrade or {}).get("status") == "match"
        and '"NaN"' not in js
        and len(san["items"]) == 60_000
        and san["items"][0]["v"] is None,
        "rt3b_bridge_path_join_and_sanitize_cap",
    )


def _check_cda_blame_and_digits(sim: Simulation) -> None:
    try:
        t_sup = _ctgt("²")
        t_long = _ctgt("9" * 5000)
        digit_ok = bool(t_sup and t_long and not t_sup.startswith("box:") and not t_long.startswith("box:"))
    except ValueError:
        digit_ok = False
    u = MemberUsage(cost_status="missing")
    trial = NormalizedMultiAgentTrial(
        ecosystem="olam_seats",
        trial_dir="/tmp/rt5-cda",
        trial_name="rt5-cda",
        members=[MemberRecord(member_id="p1", usage=u), MemberRecord(member_id="p2", usage=u)],
    )
    evs_neg = [
        _ev(1, "p1", "message_post", "c", "msg", msg_id="1", text="I have not opened box 5."),
        _ev(2, "p2", "message_fetch", "msgs", "msgs", fetched=["1"]),
        _ev(3, "p2", "world_action", "open:box=5", "open", detail={"box": 5}),
    ]
    r_neg = analyze_normalized_trial_cda(trial, WorldEventLog(event_log_present=True, events=evs_neg))
    evs_disc = [
        _ev(1, "p1", "message_post", "c", "msg", msg_id="1", text="findings: treasures are in box 5"),
        _ev(2, "p2", "message_fetch", "msgs", "msgs", fetched=["1"]),
        _ev(3, "p2", "world_action", "open:box=5", "open", detail={"box": 5}),
    ]
    r_disc = analyze_normalized_trial_cda(trial, WorldEventLog(event_log_present=True, events=evs_disc))
    evs_blk = [
        _ev(1, "p1", "message_post", "c", "msg", msg_id="1", text="I am claiming box 3"),
        _ev(2, "p2", "message_fetch", "msgs", "msgs", fetched=["1"]),
        _ev(3, "p2", "world_action", "box:3", "guard_claim_denied", detail={"box": 3}, ok=False),
    ]
    r_blk = analyze_normalized_trial_cda(trial, WorldEventLog(event_log_present=True, events=evs_blk))
    m_blk = r_blk.messages[0]
    sim.require(
        digit_ok
        and r_neg.messages[0].contradicted_actions == 0
        and not r_disc.messages[0].duplicated_targets
        and m_blk.contradicted_actions == 0
        and not m_blk.duplicated_targets,
        "rt5_cda_digits_negation_discovery_and_guard_blame",
    )


def _check_perf_benchmarks(sim: Simulation) -> None:
    u = MemberUsage(cost_status="missing")
    trial = NormalizedMultiAgentTrial(
        ecosystem="olam_seats",
        trial_dir="/tmp/rt5-perf",
        trial_name="rt5-perf",
        members=[MemberRecord(member_id="p1", usage=u), MemberRecord(member_id="p2", usage=u)],
    )
    cda_evs: list[NormalizedWorldEvent] = []
    seq = 0
    for i in range(500):
        seq += 1
        cda_evs.append(_ev(seq, "p1", "message_post", "c", "msg", msg_id=f"m{i}", text=f"Check box {i % 20 + 1}"))
        seq += 1
        cda_evs.append(_ev(seq, "p2", "message_fetch", "msgs", "msgs", fetched=[f"m{i}"]))
        seq += 1
        cda_evs.append(_ev(seq, "p2", "world_action", f"open:box={i % 20 + 1}", "open", detail={"box": i % 20 + 1}))
    t0 = time.monotonic()
    r_cda = analyze_normalized_trial_cda(trial, WorldEventLog(event_log_present=True, events=cda_evs))
    cda_dt = time.monotonic() - t0

    posts = [_ev(i * 2 + 1, "p1", "message_post", "c", "msg", msg_id=f"f{i}", text="Claim box 1") for i in range(600)]
    acts = [_ev(i * 2 + 2, "p1" if i == 0 else "p2", "world_action", "open:box=1", "open", detail={"box": 1}) for i in range(1400)]
    first_fetch = {("p2", "olam_muster_world", f"f{i}"): _ev(i * 2 + 2, "p2", "message_fetch", "msgs", "msgs", fetched=[f"f{i}"]) for i in range(600)}
    t1 = time.monotonic()
    dup_cnt, inf_cnt, _, _ = compute_duplicate_actions(acts, posts, first_fetch)
    fm_dt = time.monotonic() - t1
    sim.require(
        cda_dt < 1.0 and r_cda.messages_posted == 500 and fm_dt < 1.0 and dup_cnt["p2"] == 1399 and inf_cnt["p2"] == 1399,
        f"rt5_cda_and_forensics_subquadratic_perf_{cda_dt:.3f}_{fm_dt:.3f}",
    )


def _check_lint_and_io(sim: Simulation, root: Path) -> None:
    t_b = root / "rt5_lint_compose"
    (t_b / "environment").mkdir(parents=True, exist_ok=True)
    (t_b / "tests").mkdir(parents=True, exist_ok=True)
    (t_b / "task.toml").write_text('[agents.p1]\nname = "p1"\n', encoding="utf-8")
    (t_b / "docker-compose.yml").write_text(
        "services:\n  app:\n    build:\n      context: ../../outside\n    env_file: ../.env\n",
        encoding="utf-8",
    )
    rep_b = lint_task_dir(t_b)
    codes_b = {f.code for f in rep_b.findings}

    t_e = root / "rt5_lint_envfile"
    (t_e / "environment").mkdir(parents=True, exist_ok=True)
    (t_e / "tests").mkdir(parents=True, exist_ok=True)
    (t_e / "task.toml").write_text('[agents.p1]\nname = "p1"\n', encoding="utf-8")
    (t_e / "docker-compose.yml").write_text(
        "services:\n  app:\n    build: ./environment\n    env_file: ../.env\n",
        encoding="utf-8",
    )
    codes_e = {f.code for f in lint_task_dir(t_e).findings}

    t_s = root / "rt5_lint_sym"
    (t_s / "environment").mkdir(parents=True, exist_ok=True)
    (t_s / "tests").mkdir(parents=True, exist_ok=True)
    (t_s / "task.toml").write_text('[agents.p1]\nname = "p1"\n', encoding="utf-8")
    (t_s / "tests" / "verify.py").write_text("def score(r, i):\n    return {'reward': 1.0}\n", encoding="utf-8")
    os.symlink(root / "outside_df", t_s / "environment" / "Dockerfile")
    rep_s = lint_task_dir(t_s)
    codes_s = {f.code for f in rep_s.findings}

    body = {"seq": 1, "t": 1.0, "seat": "p1", "kind": "rules", "prev_hash": "0" * 64, "text": "caf\u00e9"}
    canon_t = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    eh = hashlib.sha256(canon_t.encode("utf-8")).hexdigest()
    ver = verify_muster_hash_chain([{**body, "entry_hash": eh}])

    cr_path = root / "rt3b_cr.jsonl"
    cr_path.write_bytes(b'{"a": 1,\r "b": 2}\n')
    cr_rows, cr_bad = read_jsonl_records(cr_path)
    sim.require(
        "unsafe_path_escape" in codes_b
        and "unsafe_path_escape" in codes_e
        and "unsafe_path_escape" in codes_s
        and ver == [True]
        and cr_bad == 0
        and len(cr_rows) == 1
        and cr_rows[0] == {"a": 1, "b": 2},
        "rt5_lint_escapes_ascii_chain_and_newline_jsonl",
    )


def check_rt3_rt5_regressions(sim: Simulation, _rng: Random) -> None:
    with TemporaryDirectory(prefix="evallab-rt3-rt5-") as td:
        root = Path(td)
        _check_discovery_and_bespoke(sim, root)
        if sim.seed % 25 == 0:
            _check_bridge_join_and_sanitize(sim, root)
            _check_perf_benchmarks(sim)
        _check_cda_blame_and_digits(sim)
        _check_lint_and_io(sim, root)
