from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from evallab.evidence import _multiagent_io
from evallab.evidence._forensics_metrics import compute_duplicate_actions
from evallab.evidence._forensics_rules import compute_auth_mismatches
from evallab.evidence._forensics_trial_builder import build_trial_slices
from evallab.evidence._multiagent_io import read_jsonl_records, sanitize_json_value
from evallab.evidence._olam_muster_detail import verify_muster_hash_chain
from evallab.evidence._olam_world_parsers import parse_muster_world_rows
from evallab.evidence.multiagent_adapter import (
    MemberRecord,
    MemberUsage,
    NormalizedMultiAgentTrial,
    discover_trial_dirs,
    read_multiagent_trial,
)
from evallab.evidence.seat_cda import _ctgt, analyze_normalized_trial_cda
from evallab.evidence.seat_task_lint import lint_task_dir
from evallab.evidence.seat_unified_bridge import (
    UnifiedBridgeReport,
    analyze_unified_bridge,
    format_bridge_json,
)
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


def _write_olam_trial_for_bridge(
    tdir: Path, reward: float, *, task_name: str = "shared_task", refusals: int = 0
) -> None:
    (tdir / "seats" / "p1" / "agent").mkdir(parents=True, exist_ok=True)
    (tdir / "seats" / "p2" / "agent").mkdir(parents=True, exist_ok=True)
    (tdir / "verifier").mkdir(parents=True, exist_ok=True)
    evs = [
        {"seq": 1, "t": 1.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True},
        {"seq": 2, "t": 2.0, "seat": "p2", "kind": "rules", "method": "GET", "status": 200, "ok": True},
    ]
    evs.extend(
        {"seq": i, "t": float(i), "seat": "p1", "kind": "rules", "method": "GET", "status": 500, "ok": False}
        for i in range(3, 3 + refusals)
    )
    (tdir / "verifier" / "events.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in evs), encoding="utf-8"
    )
    (tdir / "verifier" / "reward.json").write_text(
        json.dumps({"reward": reward}), encoding="utf-8"
    )
    (tdir / "result.json").write_text(
        json.dumps(
            {
                "trial_name": tdir.name,
                "task_name": task_name,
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
    _write_olam_trial_for_bridge(real_a, 1.0)
    _write_olam_trial_for_bridge(disc_root / "job.checkpoints" / "snap_1", 0.0)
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


def _check_link_containment(sim: Simulation, root: Path) -> None:
    trials = root / "trial_links"
    tasks = root / "task_links"
    marker = f"outside_contents_{sim.seed:x}"
    result = json.dumps({"trial_name": marker, "verifier_result": {"rewards": {"reward": 0.5}}})
    toml = f'[task]\nname = "{marker}"\n'
    result_file, toml_file = root / "outside.json", root / "outside.toml"
    result_file.write_text(result, encoding="utf-8")
    toml_file.write_text(toml, encoding="utf-8")
    live, local = trials / "live", tasks / "local"
    live.mkdir(parents=True)
    local.mkdir(parents=True)
    (live / "result.json").write_text(result, encoding="utf-8")
    (local / "task.toml").write_text(toml, encoding="utf-8")
    (trials / "alias").symlink_to(live, target_is_directory=True)
    sim.require(read_multiagent_trial(trials / "alias").trial_name == marker, "rt3_alias_positive_control")
    sim.require(lint_task_dir(local).task_name == marker, "rt5_lint_positive_control")

    for mode in ("escape", "broken", "cycle"):
        trial, task = trials / mode, tasks / mode
        trial.mkdir()
        task.mkdir()
        for link, outside in ((trial / "result.json", result_file), (task / "task.toml", toml_file)):
            target = {"escape": outside, "broken": link.with_name("missing"), "cycle": link}[mode]
            link.symlink_to(target)
        bare = trials / f"{mode}_link"
        bare.symlink_to({"escape": result_file, "broken": trials / "missing", "cycle": bare}[mode])
        sim.require(discover_trial_dirs(bare) == ([], None, []), f"rt3_discover_link_{mode}")
        norm, lint = read_multiagent_trial(trial), lint_task_dir(task)
        sim.require(
            norm.trial_name == mode and norm.rewards is None and "result_json:missing" in norm.anomalies
            and marker not in norm.model_dump_json(), f"rt3_adapter_link_{mode}",
        )
        codes = {finding.code for finding in lint.findings}
        expected = "missing_task_toml" if mode == "broken" else "unsafe_path_escape"
        sim.require(not lint.passed and codes == {expected} and marker not in lint.model_dump_json(),
                    f"rt5_lint_link_{mode}")
    sim.require(discover_trial_dirs(trials) == ([live], None, []), "rt3_link_tree_only_real_trial")

    deep = root / "bounded_tree"
    boundary = deep.joinpath(*("level",) * 15)
    near, far = boundary / "near", boundary / "level" / "far"
    for trial in (near, far):
        trial.mkdir(parents=True)
        (trial / "result.json").write_text(result, encoding="utf-8")
    sim.require(discover_trial_dirs(deep)[0] == [near] and discover_trial_dirs(far)[0] == [far],
                "rt3_discovery_depth_boundary")


class _OrderedScan(Iterator[os.DirEntry[str]]):
    def __init__(self, entries: list[os.DirEntry[str]]) -> None:
        self.entries = iter(entries)

    def __next__(self) -> os.DirEntry[str]:
        return next(self.entries)

    def __enter__(self) -> _OrderedScan:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.entries = iter(())


def _bridge_in_directory_order(
    root: Path, tasks: Path, *, reverse: bool
) -> tuple[UnifiedBridgeReport, str, dict[str, Any]]:
    scandir, listdir = os.scandir, os.listdir
    with scandir(root) as entries:
        ordered = sorted(entries, key=lambda e: e.name, reverse=reverse)
    names = [e.name for e in ordered]
    assert len(names) == 2

    def scan(path: Any = ".") -> Any:
        return _OrderedScan(ordered) if path in (root, str(root)) else scandir(path)

    def listing(path: Any = ".") -> Any:
        return names.copy() if path in (root, str(root)) else listdir(path)

    with patch.object(os, "scandir", scan), patch.object(os, "listdir", listing):
        report = analyze_unified_bridge(root, task_root=tasks, include_regrade=True)
        return report, format_bridge_json(report), run_detectors(root)


def _check_bridge_join_and_sanitize(sim: Simulation, root: Path) -> None:
    b_root = root / "rt3b_bridge"
    t_root = root / "rt3b_tasks"
    task_name, trial_name = 'task "<& 雪', 'trial "<& 雪'
    wdir = t_root / task_name / "environment" / "world"
    vdir = t_root / task_name / "tests"
    wdir.mkdir(parents=True, exist_ok=True)
    vdir.mkdir(parents=True, exist_ok=True)
    (wdir / "instance.json").write_text("{}", encoding="utf-8")
    (vdir / "verify.py").write_text("def score(r, i):\n    return {'reward': 1.0}\n", encoding="utf-8")
    t1, t2 = (b_root / arm / trial_name for arm in ("arm1", "arm2"))
    _write_olam_trial_for_bridge(t1, 0.0, task_name=task_name, refusals=6)
    _write_olam_trial_for_bridge(t2, 1.0, task_name=task_name)
    rep, js, ww = _bridge_in_directory_order(b_root, t_root, reverse=False)
    reverse = _bridge_in_directory_order(b_root, t_root, reverse=True)
    sim.require((rep, js, ww) == reverse, "rt3b_bridge_and_detectors_reverse_directory_order")
    sim.require(json.loads(js) == rep.model_dump(mode="json"), "rt3b_bridge_json_roundtrip")
    sim.require(len(rep.trials) == ww["trials_scanned"] == len(ww["trials"]) == 2, "rt3b_trial_count")
    for tr, wr, path, reward in zip(rep.trials, ww["trials"], (t1, t2), (0.0, 1.0), strict=True):
        sim.require(
            tr.trial_key == tr.trial_dir == wr["path"] == str(path) and tr.task_name == task_name
            and tr.trial_name == wr["trial"] == trial_name and tr.reward == wr["reward"] == reward
            and (tr.muster_regrade or {}).get("status") == ("mismatch" if path == t1 else "match"),
            "rt3b_hostile_names_path_join_and_regrade",
        )
        hits = {k: v["count"] for k, v in wr["detectors"].items() if v["fired"]}
        sim.require(
            tr.detectors_triggered == wr["triggered"] and tr.detectors_counts == hits
            and hits.get("tool_friction_storm", 0) == (6 if path == t1 else 0),
            "rt3b_trial_detector_parity",
        )
    sim.require(
        rep.detectors.detector_names == ww["detector_names"] and rep.detectors.trials_scanned == 2
        and {k: v.model_dump() for k, v in rep.detectors.summary.items()}
        == {k: {f: v[f] for f in ("trials_flagged", "total_hits", "rate")} for k, v in ww["summary"].items()}
        and rep.detectors.summary["tool_friction_storm"].model_dump()
        == {"trials_flagged": 1, "total_hits": 6, "rate": 0.5},
        "rt3b_detector_rollup_parity",
    )
    big = {"items": [{"k": i, "v": float("nan") if i == 0 else i} for i in range(60_000)]}
    san = sanitize_json_value(big, max_nodes=250_000, strict_cap=True)
    sim.require(
        '"NaN"' not in js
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


def _check_duplicate_visibility(sim: Simulation) -> None:
    owner, peer, observer = Random(sim.seed).sample(("p1", "p2", "p3"), 3)
    roster = {owner, peer, observer}
    trial = NormalizedMultiAgentTrial(ecosystem="olam_seats", trial_dir="trial", trial_name="trial",
        members=[MemberRecord(member_id=m, usage=MemberUsage(cost_status="missing")) for m in sorted(roster)])
    action = {"box": 1 + sim.seed % 23, "seat": owner}
    delivered = {"messages": [{"id": 1}]}
    specs = (
        (owner, "open", action, {}),
        (owner, "msg", {"text": "Opened the box", "from": observer}, {"id": 1}),
        (observer, "msgs", {"seat": peer}, delivered),
        (peer, "open", action, {}),
        (peer, "msgs", {"seat": peer}, delivered),
        (peer, "open", action, {}),
        (owner, "open", action, {}),
    )
    rows = [
        {"seq": i, "seat": actor, "kind": kind, "method": "GET" if kind == "msgs" else "POST",
         "request": request, "response": response, "ok": True, "status": 200}
        for i, (actor, kind, request, response) in enumerate(specs, 1)
    ]
    raw, *_ = parse_muster_world_rows(rows)
    events = [NormalizedWorldEvent.model_validate(event) for event in raw]
    world = WorldEventLog(event_log_present=True, events=events)
    mismatches, flagged, _ = compute_auth_mismatches(trial, world, roster)
    sim.require(
        [(ev.actor, ev.claimed_actor) for ev in events] == [
            (owner, owner), (owner, observer), (observer, peer), (peer, owner),
            (peer, peer), (peer, owner), (owner, owner),
        ] and mismatches == 4 and flagged == roster, "rt5_author_claims_do_not_confer_identity",
    )
    slices = build_trial_slices(trial, world, roster)
    duplicates, informed, keys, details = compute_duplicate_actions(
        slices.all_in_play_actions, slices.peer_posts, slices.first_fetch
    )
    sim.require(
        duplicates == {peer: 2} and informed == {peer: 1} and keys == {("olam_muster_world", 6)}
        and [(d["seq"], d["first_actor"], d["actor"], d["informed"]) for d in details]
        == [(4, owner, peer, False), (6, owner, peer, True)], "rt5_only_own_prior_fetch_counts",
    )


def _chain_row(seq: int, previous: str, seat: str) -> dict[str, Any]:
    body = {"seq": seq, "prev_hash": previous, "seat": seat, "kind": "rules", "text": "café"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=bool(seq % 2))
    return {**body, "entry_hash": hashlib.sha256(encoded.encode("utf-8")).hexdigest()}


def _check_hash_chain(sim: Simulation) -> None:
    original: list[dict[str, Any]] = []
    previous = "0" * 64
    for seq in range(1, 6):
        row = _chain_row(seq, previous, "p1")
        original.append(row)
        previous = row["entry_hash"]
    i = 1 + sim.seed % 3
    prefix, row, tail = original[:i], original[i], original[i + 1:]
    rehashed = _chain_row(i + 1, row["prev_hash"], "p2")
    wrong_seq = _chain_row(i + 2, row["prev_hash"], "p1")
    cases = (
        ("valid", original, len(original)),
        ("reordered", [*prefix, tail[0], row, *tail[1:]], i),
        ("duplicated", [*prefix, row, row, *tail], i + 1),
        ("altered_body", [*prefix, {**row, "seat": "p2"}, *tail], i),
        ("rehashed_stale_successor", [*prefix, rehashed, *tail], i + 1),
        ("rehashed_wrong_seq", [*prefix, wrong_seq, *tail], i),
    )
    for label, rows, intact in cases:
        expected = [True] * intact + [False] * (len(rows) - intact)
        sim.require(verify_muster_hash_chain(rows) == expected, f"rt3_chain_{label}")
    sim.require(verify_muster_hash_chain([{"seq": 1}]) is None, "rt3_unsigned_is_unmeasured")


def _check_jsonl(sim: Simulation, root: Path) -> None:
    path = root / "mixed.jsonl"
    path.write_bytes(
        b'{"a": 1,\r "b": 2}\r\n\n{invalid}\n[]\n\xff\n'
        b'{"text":"bad:\xff","values":[NaN,Infinity,-Infinity,1.25],"escaped":"\\ud800"}\n{"end":1}'
    )
    rows, errors = read_jsonl_records(path)
    safe = sanitize_json_value(rows)
    expected = [{"a": 1, "b": 2}, {"text": "bad:\ufffd", "values": [None, None, None, 1.25],
                "escaped": "?"}, {"end": 1}]
    sim.require(errors == 3 and safe == expected, "rt5_mixed_jsonl_errors_and_recovery")
    strict = json.dumps(safe, ensure_ascii=False, allow_nan=False).encode("utf-8")
    sim.require(json.loads(strict) == expected, "rt5_sanitized_strict_utf8_json")
    with patch.object(_multiagent_io, "_MAX_JSONL_BYTES", 128):
        for size, accepted in ((128, True), (129, False)):
            path.write_bytes(b'{"ok":1}'.ljust(size - 1) + b"\n")
            sim.require(read_jsonl_records(path) == (([{"ok": 1}], 0) if accepted else ([], 1)),
                        f"rt5_single_line_byte_limit_{size}")
    try:
        sanitize_json_value([[1]], max_nodes=1, strict_cap=True)
    except ValueError:
        return
    sim.require(False, "rt5_sanitize_strict_cap_rejects_partial_result")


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

    sim.require(
        "unsafe_path_escape" in codes_b
        and "unsafe_path_escape" in codes_e
        and "unsafe_path_escape" in codes_s,
        "rt5_lint_escapes",
    )


def check_rt3_rt5_regressions(sim: Simulation, _rng: Random) -> None:
    with TemporaryDirectory(prefix="evallab-rt3-rt5-") as td:
        root = Path(td).resolve()
        _check_discovery_and_bespoke(sim, root)
        _check_link_containment(sim, root)
        _check_duplicate_visibility(sim)
        _check_hash_chain(sim)
        _check_jsonl(sim, root)
        if sim.seed % 25 == 0:
            _check_bridge_join_and_sanitize(sim, root)
            _check_perf_benchmarks(sim)
        _check_cda_blame_and_digits(sim)
        _check_lint_and_io(sim, root)
