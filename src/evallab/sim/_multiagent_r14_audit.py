from __future__ import annotations

import json
import math
from collections.abc import Callable
from functools import partial
from itertools import combinations
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory
from typing import Any

from evallab.evidence._decompose_models import (
    ArmDecompositionSummary,
    PaceResourceVector,
    compute_best_of_k_solo,
)
from evallab.evidence._decompose_stats import compare_paired_arms, exact_sign_flip_p
from evallab.evidence._forensics_shell import is_mutating_shell_cmd
from evallab.evidence._forensics_shell_lex import split_shell_tokens
from evallab.evidence._multiagent_io import MemberRecord, MemberUsage
from evallab.evidence._olam_world_parsers import parse_muster_world_rows
from evallab.evidence._seat_html_cda import merge_corpus_cda
from evallab.evidence.multiagent_adapter import NormalizedMultiAgentTrial
from evallab.evidence.seat_cda import analyze_normalized_trial_cda
from evallab.evidence.seat_decompose import _compute_pace, decompose_coordination
from evallab.evidence.seat_html_report import _build_trial_timeline, write_seat_html_report
from evallab.evidence.world_events import NormalizedWorldEvent, WorldEventLog
from evallab.sim._multiagent_cda_html import _sign_v2_rows, _write_olam_trial
from evallab.sim.engine import Simulation


def _value_error(call: Callable[[], object]) -> str:
    try:
        call()
    except ValueError as exc:
        return str(exc)
    return ""


def _check_r14_paired_limits(sim: Simulation) -> None:
    for deltas, expected in (
        ([], (None, False)),
        ([0.0, 0.0], (1.0, True)),
        ([1e15], (1.0, True)),
        ([1e15, -1e15, 3.0, 1.0], (0.75, True)),
    ):
        for sign in (-1, 1):
            sim.require(
                exact_sign_flip_p([sign * d for d in deltas]) == expected,
                f"r14_signflip_boundary_{deltas}_{sign}",
            )
    good = {"t": [0.0]}
    for v in (math.nan, math.inf, -math.inf):
        sim.require("finite" in _value_error(partial(exact_sign_flip_p, [v])), f"r14_flip_{v}")
        bad = {"t": [v]}
        for a, b in ((bad, good), (good, bad)):
            sim.require(
                "finite" in _value_error(partial(compare_paired_arms, a, b)),
                f"r14_paired_nonfinite_{a}_{b}",
            )
    for unpaired in ({}, {"t": []}, {"other": [1.0]}):
        sim.require(
            "no tasks" in _value_error(partial(compare_paired_arms, good, unpaired)),
            f"r14_paired_no_scores_{unpaired}",
        )
    ties = compare_paired_arms({"a": [0.0, 0.0], "b": [1.0, 1.0]}, {"a": [0.0] * 3, "b": [1.0]})
    sim.require(
        (ties.candidate_better, ties.baseline_better, ties.ties) == (0, 0, 2)
        and ties.difference == 0.0 and ties.ci_tasks == ties.ci_rerun == (0.0, 0.0)
        and ties.p_paired_t == ties.p_rerun == ties.p_signflip == ties.p_mcnemar == 1.0,
        "r14_paired_all_ties",
    )
    a, b = {"t": [-1e15]}, {"t": [-1e15 + 2.0, -1e15 + 4.0]}
    for cmp, sign in ((compare_paired_arms(a, b), 1), (compare_paired_arms(b, a), -1)):
        sim.require(
            cmp.n_tasks == 1 and cmp.difference == 3.0 * sign
            and cmp.p_rerun == cmp.p_perm_rerun == 2 / 3 and cmp.perm_rerun_exact
            and cmp.p_signflip == 1.0 and cmp.signflip_exact and cmp.ci_tasks is None,
            f"r14_paired_single_task_{sign}",
        )


def _check_r14_paired_magnitude(sim: Simulation) -> None:
    for offset in (-1e15, 1e15):
        base = {"a": [offset, offset + 2], "b": [offset + 2, offset + 4, offset + 6]}
        cand = {"a": [offset + 4, offset + 6, offset + 8], "b": [offset + 4, offset + 6]}
        forward = compare_paired_arms(base, cand, level=0.5)
        reverse = compare_paired_arms(cand, base, level=0.5)
        sim.require(
            forward.difference == -reverse.difference and forward.p_rerun == reverse.p_rerun,
            "r14_paired_arm_reversal",
        )
        for cmp, sign in ((forward, 1), (reverse, -1)):
            tag = f"r14_paired_{offset}_{sign}"
            sim.require(
                cmp.task_deltas == {"a": 5.0 * sign, "b": 1.0 * sign}
                and cmp.difference == 3.0 * sign
                and cmp.baseline_mean == offset + 4 - 1.5 * sign
                and cmp.candidate_mean == offset + 4 + 1.5 * sign,
                f"{tag}_macro_means",
            )
            sim.require(
                cmp.se_tasks == 2.0 and cmp.se_rerun is not None
                and math.isclose(cmp.se_rerun, math.sqrt(7 / 6))
                and cmp.df_rerun is not None and 0 < cmp.df_rerun < math.inf,
                f"{tag}_sampling_error",
            )
            sim.require(
                cmp.p_signflip == 0.5 and cmp.signflip_exact
                and cmp.p_paired_t is not None
                and math.isclose(cmp.p_paired_t, 2 * math.atan(2 / 3) / math.pi)
                and cmp.p_rerun is not None and 0 < cmp.p_rerun < 1,
                f"{tag}_p",
            )
            ci_t, ci_r = cmp.ci_tasks, cmp.ci_rerun
            sim.require(
                ci_t is not None and math.isclose(ci_t[0], cmp.difference - 2)
                and math.isclose(ci_t[1], cmp.difference + 2)
                and ci_r is not None and all(math.isfinite(v) for v in ci_r)
                and ci_r[0] < cmp.difference < ci_r[1],
                f"{tag}_intervals",
            )


def _check_r14_decompose(sim: Simulation) -> None:
    base_o = {f"t{i}": [1e15] for i in range(6)}
    cand_o = {f"t{i}": [1e15 + 10.0] for i in range(6)}
    cmp = compare_paired_arms(base_o, cand_o)
    sim.require(
        cmp.p_signflip == 0.03125 and cmp.p_perm_rerun == 0.03125 and cmp.perm_rerun_exact,
        "r14_perm_centered_huge_offset",
    )
    sf_p, sf_ex = exact_sign_flip_p([0.5, -0.5 + 2**-19, 0.5, -0.5 + 2**-48])
    sim.require(sf_ex and sf_p == 0.75, "r14_sign_flip_no_unit_floor")

    pace = PaceResourceVector(mean_cost_usd=0.01)
    solo_a = ArmDecompositionSummary(
        role="solo",
        path="s",
        seats_min=1,
        seats_max=1,
        n_tasks_total=4,
        n_tasks_shared=4,
        n_trials_shared=7,
        score_macro=0.325,
        score_micro=2.6 / 7,
        pace=pace,
    )
    team_a = solo_a.model_copy(update={
        "role": "team", "seats_min": 2, "seats_max": 2, "n_trials_shared": 4,
        "score_macro": 0.5, "score_micro": 0.5,
    })
    solo_out = {"t0": [0.4, 0.5], "t1": [0.4, 0.4], "t2": [0.45, 0.45], "t3": [0.0]}
    team_out = {k: [0.5] for k in solo_out}
    team_tr: dict[str, list[NormalizedMultiAgentTrial]] = {k: [] for k in solo_out}
    bok = compute_best_of_k_solo(
        ["t0", "t1", "t2", "t3"], solo_out, team_out, team_tr, solo_a, team_a, 2
    )
    assert bok is not None and bok.unbiased_score_macro is not None
    sim.require(
        bok.unbiased_score_macro <= bok.empirical_max_macro + 1e-12
        and abs(bok.empirical_max_macro - 0.45) < 1e-12 and bok.projected_cost_usd == 0.02,
        "r14_bok_subset_aligned",
    )
    bok_none = compute_best_of_k_solo(
        ["t0", "t1", "t2", "t3"], solo_out, team_out, team_tr, solo_a, team_a, 5
    )
    assert bok_none is not None
    sim.require(
        bok_none.unbiased_score_macro is None and bok_none.n_tasks_unbiased == 0
        and math.isclose(bok_none.empirical_max_macro, fmean(max(xs) for xs in solo_out.values())),
        "r14_bok_sparse_fallback",
    )
    _check_r14_best_of_k(sim, solo_a, team_a)


def _check_r14_best_of_k(
    sim: Simulation, solo: ArmDecompositionSummary, team: ArmDecompositionSummary
) -> None:
    solo_out = {"a": [1.0, 0.0, 1.0, (1 + sim.seed % 7) / 8], "b": [0.75, 0.25, 0.0]}
    shared = list(solo_out)
    team_out = {t: [0.5] for t in shared}
    trial = NormalizedMultiAgentTrial(trial_dir="", trial_name="t", ecosystem="single_agent")
    trials = {"a": [
        trial.model_copy(update={"rewards": {"best_attempt": v, "selection_gap": v}})
        for v in (math.nan, math.inf, -math.inf)
    ], "b": [trial.model_copy(update={"rewards": {"best_attempt": 0.75}})]}
    estimate = partial(compute_best_of_k_solo, shared, solo_out, team_out, trials)
    previous = 0.0
    for k in range(1, 4):
        expected = fmean(fmean(max(c) for c in combinations(xs, k)) for xs in solo_out.values())
        bok = estimate(solo, team, k)
        assert bok is not None and bok.unbiased_score_macro is not None
        actual = bok.unbiased_score_macro
        if k == 1:
            sim.require(actual == fmean(fmean(xs) for xs in solo_out.values()), "r14_bok_identity")
        sim.require(
            bok.n_tasks_eligible == bok.n_tasks_unbiased == 2
            and previous <= actual <= bok.empirical_max_macro == 0.875
            and math.isclose(actual, expected, rel_tol=1e-12)
            and bok.team_minus_best_of_k is not None
            and math.isclose(bok.team_minus_best_of_k, 0.5 - expected, abs_tol=1e-12),
            f"r14_bok_enumerated_max_k{k}",
        )
        sim.require(
            bok.oracle_attempt_pool_mean == 0.75 and bok.mean_selection_gap is None,
            "r14_bok_nonfinite_auxiliary_rewards",
        )
        previous = actual
    zero = trial.model_copy(update={"total_cost_usd": 0.0, "cost_complete": True})
    partial_cost = trial.model_copy(update={"known_cost_usd": 0.02})
    paid = trial.model_copy(update={"total_cost_usd": 0.04, "cost_complete": True})
    for label, samples, total, mean, macro, count, complete in (
        ("unknown", {"a": [trial]}, None, None, None, 0, 0),
        ("zero", {"a": [zero, trial]}, 0.0, 0.0, 0.0, 1, 1),
        ("mixed", {"a": [zero, partial_cost, trial], "b": [paid]}, 0.06, 0.02, 0.025, 3, 2),
    ):
        pace = _compute_pace(samples, solo.score_macro)
        sim.require(
            (pace.total_cost_usd, pace.mean_cost_usd, pace.mean_cost_usd_macro,
             pace.trials_with_cost, pace.cost_complete_trials) == (total, mean, macro, count, complete),
            f"r14_pace_accounting_{label}",
        )
        bok = estimate(solo.model_copy(update={"pace": pace}), team, 2)
        sim.require(
            bok is not None and bok.projected_cost_usd == (None if macro is None else 2 * macro),
            f"r14_bok_projected_cost_{label}",
        )


def _write_scored_trial(path: Path, reward: str) -> None:
    (path / "verifier").mkdir(parents=True)
    (path / "result.json").write_text(
        json.dumps({"trial_name": path.name, "task_name": "t"}), encoding="utf-8"
    )
    (path / "verifier" / "reward.txt").write_text(reward, encoding="utf-8")


def _check_r14_unscored_arm(sim: Simulation) -> None:
    with TemporaryDirectory() as tmp:
        solo, control = Path(tmp) / "solo", Path(tmp) / "control"
        solo.mkdir()
        _write_scored_trial(control / "t__0", "0.5")
        report = partial(decompose_coordination, solo, control, control, best_of_k=1)
        sim.require("no Harbor trials" in _value_error(report), "r14_bok_empty_arm")
        for i, reward in enumerate(("nan", "inf", "-inf")):
            _write_scored_trial(solo / f"t__{i}", reward)
        sim.require("no scored tasks" in _value_error(report), "r14_bok_no_finite_scores")
        all_trials = report(counting="all")
        bok = all_trials.best_of_k_solo
        sim.require(
            all_trials.arms["solo"].n_trials_shared == 3
            and bok is not None and bok.unbiased_score_macro == 0.0,
            "r14_bok_all_counts_unscored_as_failure",
        )
        _write_scored_trial(solo / "t__3", "0.75")
        valid = report()
        bok = valid.best_of_k_solo
        sim.require(
            valid.arms["solo"].n_trials_shared == 1 and valid.unscored_trials["solo"] == 3
            and bok is not None and bok.unbiased_score_macro == 0.75,
            "r14_bok_valid_excludes_nonfinite",
        )


def _check_r14_cda(sim: Simulation) -> None:
    zu = MemberUsage(cost_status="zero_no_model")
    ms = [MemberRecord(member_id=s, trajectory_status="missing", usage=zu) for s in ("p1", "p2")]
    tr2 = NormalizedMultiAgentTrial(
        trial_dir="", trial_name="r14_cda", ecosystem="olam_seats", members=ms
    )
    m_tr = "opened box 1 = FLAG (room 1 treasure), room 2: empty"
    m_un = "boxes 33-36 are unopened"
    c_ok = {"target": "4", "owner": "p1", "used": False}
    specs: list[tuple[str, str, str, int, dict[str, Any], dict[str, Any]]] = [
        ("p1", "open", "POST", 200, {"box": 1}, {"box": 1, "room": 1, "flag": True}),
        ("p1", "claim", "POST", 200, {"box": 4}, c_ok),
        ("p1", "release", "POST", 200, {"box": 4}, {"released": "4"}),
        (
            "p1",
            "msg",
            "POST",
            200,
            {"text": "box 4 open"},
            {"id": 1, "from": "p1", "text": "box 4 open"},
        ),
        ("p1", "msg", "POST", 200, {"text": m_tr}, {"id": 2, "from": "p1", "text": m_tr}),
        ("p1", "msg", "POST", 200, {"text": m_tr}, {"id": 3, "from": "p1", "text": m_tr}),
        ("p1", "msg", "POST", 200, {"text": m_un}, {"id": 4, "from": "p1", "text": m_un}),
        ("p1", "msg", "POST", 200, {"text": m_un}, {"id": 5, "from": "p1", "text": m_un}),
        ("p2", "msgs", "GET", 200, {}, {"read_up_to": 5, "unread_count": 0}),
        ("p2", "open", "POST", 200, {"box": 4}, {"box": 4, "room": 1, "flag": True}),
        ("p2", "open", "POST", 200, {"box": 33}, {"box": 33, "room": 5, "flag": False}),
        ("p1", "open", "POST", 200, {"box": 34}, {"box": 34, "room": 5, "flag": False}),
    ]
    evs = [
        NormalizedWorldEvent.model_validate(r)
        for r in parse_muster_world_rows(_sign_v2_rows(specs))[0]
    ]
    evs[8] = evs[8].model_copy(update={"ts_epoch": 150.0})
    rep = analyze_normalized_trial_cda(tr2, WorldEventLog(event_log_present=True, events=evs))
    sim.require(rep.ignored_messages == 0, "r14_cda_no_false_ignored")
    sim.require(rep.triggered_actions == 2, "r14_cda_dedup_triggered")
    sim.require(
        sum(m.avoided_duplicate_targets for m in rep.messages) == 2
        and rep.avoided_duplicate_targets == 1,
        "r14_cda_dedup_avoided",
    )


def _check_r14_muster_rows(sim: Simulation) -> None:
    base = {"seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True}
    rows: list[dict[str, Any]] = [
        {**base, "seq": 5, "t": 100.0, "request": {"box": 1}},
        {**base, "seq": True, "t": True, "status": True, "ok": 1, "request": [1], "response": "?"},
        {**base, "seq": -1, "t": math.nan, "response": {"room": True}},
        {"seq": 2, "ts": 101.0, "kind": "admin.close", "status": 200, "ok": True},
        {**base, "seq": 0, "t": math.inf},
        {**base, "seq": "9", "t": -math.inf},
        {"seat": "p2"},
    ]
    events, close_seq, close_ts, close_epoch = parse_muster_world_rows(rows)
    sim.require(
        [e["seq"] for e in events] == [5, 6, 7, 2, 8, 9, 10],
        "r14_muster_input_order_and_seq_fallback",
    )
    sim.require(
        [e["ts_epoch"] for e in events] == [100.0, None, None, 101.0, None, None, None]
        and all(events[i]["ts"] is None for i in (1, 2, 4, 5, 6)),
        "r14_muster_invalid_timestamps_absent",
    )
    sim.require(
        events[1]["status_code"] is None and not events[1]["accepted"]
        and "room" not in events[2]["detail"] and not events[-1]["accepted"],
        "r14_muster_malformed_fields_not_coerced",
    )
    sim.require(
        (close_seq, close_ts, close_epoch) == (2, "1970-01-01T00:01:41+00:00", 101.0)
        and [e["phase"] for e in events] == ["play"] * 3 + ["lifecycle"] + ["post_play"] * 3,
        "r14_muster_close_uses_input_order",
    )


def _check_r14_shell(sim: Simulation) -> None:
    toks = split_shell_tokens("echo $'\\cß' $'\\cﬁ' $'\\c\\\\'")
    sim.require(len(toks) == 4 and all(len(x) == 1 for x in toks[1:]), "r14_lex_nonascii_ctrl")
    for cmd, words in (
        ('echo "a \'nested\' quote" \'say "hi"\' ""', ["echo", "a 'nested' quote", 'say "hi"', ""]),
        (r"echo a\ b \; \| \> \&", ["echo", "a b", ";", "|", ">", "&"]),
        (r'echo "a \"quote\""end', ["echo", 'a "quote"end']),
    ):
        sim.require(split_shell_tokens(cmd) == words, f"r14_shell_words_{cmd!r}")
    for cmd in (
        "echo ok # c \\\nrm -f f",
        "echo ok \\\r\nrm -f f",
        'sort $"-o" f /etc/hosts',
        "sort $'-o\\x00junk' f /etc/hosts",
        "echo ok > out.txt",
        "echo ok >> out.txt",
        "ls && sed -i 's/old/new/' sample.txt",
        "ls; python -c \"open('out.txt', 'w').write('sample')\"",
        "echo sample | tee out.txt",
        'echo "$(pwd)"',
        "echo `pwd`",
        "cat <<END\n$(pwd)\nEND",
    ):
        sim.require(is_mutating_shell_cmd(cmd), f"r14_shell_potential_write_{cmd!r}")
    for cmd in (
        'echo "rm -rf"',
        'grep ">" file',
        "git status",
        "ls",
        "ls 2>&1",
        "ls >/dev/null",
        r"echo \> out.txt",
        "git status && ls; echo ready | cat",
        "cat <<'END'\n$(pwd) > out.txt\nEND",
    ):
        sim.require(not is_mutating_shell_cmd(cmd), f"r14_shell_read_only_{cmd!r}")


def _check_r14_timeline(sim: Simulation) -> None:

    tr = NormalizedMultiAgentTrial(trial_dir="", trial_name="t", ecosystem="olam_seats", members=[])
    evs = [
        NormalizedWorldEvent(
            seq=i,
            actor="p1",
            kind="world_action",
            visibility="public",
            source_format="olam_muster_world",
            ts_epoch=v,
        )
        for i, v in ((4, None), (2, 1e308), (3, None), (1, -1e308))
    ]
    tl = _build_trial_timeline(
        tr, WorldEventLog(event_log_present=True, events=evs, end_of_play_ts_epoch=0.0), {}
    )
    nodes = tl["events"]
    sim.require([e["seq"] for e in nodes] == [1, 2, 3, 4], "r14_timeline_missing_last")
    sim.require(
        all(math.isfinite(e["x_pos"]) for e in nodes)
        and nodes[0]["x_pos"] == 0 < nodes[1]["x_pos"] == 1000
        and 1000 < nodes[2]["x_pos"] < nodes[3]["x_pos"]
        and tl["end_of_play_x"] == 500.0,
        "r14_html_extreme_ts_finite",
    )
    missing = _build_trial_timeline(
        tr, WorldEventLog(event_log_present=True, events=[evs[0], evs[2]]), {}
    )
    sim.require(
        [(e["seq"], e["x_pos"]) for e in missing["events"]] == [(3, 1.0), (4, 2.0)]
        and missing["end_of_play_x"] is None,
        "r14_timeline_no_clock",
    )


def _check_r14_merge_cda(sim: Simulation) -> None:
    empty = merge_corpus_cda([])
    zero = {"cda": {"compliant_unread_blocks": 3, "guard_impact": {"unread_blocks_count": 0}}}
    sim.require(
        empty["compliant_unread_blocks"] == empty["guard_impact"]["unread_blocks_count"] == 0
        and empty["guard_impact"]["post_block_fetch_compliance_rate"] is None
        and empty["sender_causal_credit"] == {},
        "r14_cda_empty_unmeasured",
    )
    sim.require(merge_corpus_cda([{}, {"cda": None}, zero]) == empty, "r14_cda_zero_blocks")
    parts = [
        {"cda": {"messages_posted": 3, "sender_raw_credit": {"p1": 1, "p2": 3},
                 "compliant_unread_blocks": 1, "guard_impact": {
                     "unread_blocks_count": 4, "post_block_fetch_compliance_rate": 0.75,
                 }}},
        {"cda": {"messages_fetched": 2, "sender_raw_credit": {"p1": 2, "p3": 2},
                 "guard_impact": {"unread_blocks_count": 2, "post_block_fetch_compliance_rate": 0.5}}},
    ]
    merged = merge_corpus_cda(parts)
    sim.require(
        merged["messages_posted"] == 3 and merged["messages_fetched"] == 2
        and merged["sender_causal_credit"] == {"p1": 0.375, "p2": 0.375, "p3": 0.25}
        and merged["compliant_unread_blocks"] == 2 and merged["guard_impact"]["unread_blocks_count"] == 6
        and merged["guard_impact"]["post_block_fetch_compliance_rate"] == round(2 / 6, 6),
        "r14_cda_weighted_partial_corpora",
    )
    mc = merge_corpus_cda(
        [
            {
                "cda": {
                    "guard_impact": {
                        "unread_blocks_count": 4,
                        "post_block_fetch_compliance_rate": math.nan,
                    }
                }
            },
            {
                "cda": {
                    "guard_impact": {
                        "unread_blocks_count": 4,
                        "post_block_fetch_compliance_rate": 2.5,
                    }
                }
            },
            {"cda": {"compliant_unread_blocks": 99, "guard_impact": {"unread_blocks_count": 2}}},
        ]
    )
    rate = mc["guard_impact"]["post_block_fetch_compliance_rate"]
    sim.require(rate == 0.6 and mc["compliant_unread_blocks"] == 6, "r14_merge_cda_rate_clamped")


def _check_r14_html(sim: Simulation) -> None:
    with TemporaryDirectory() as tmp:
        tp = Path(tmp)
        rows = _sign_v2_rows([("p1", "open", "POST", 200, {"box": 1}, {"box": 1, "room": 1})])
        _write_olam_trial(tp / "job" / "t1__a", ("p1",), rows, 1.0)
        render = partial(
            write_seat_html_report, tp / "job",
            title=f"Bad{chr(0xD800)}Title", label=f"Bad{chr(0xDFFF)}Label",
        )
        first = render(tp / "first.html").read_bytes()
        render(tp / "second.html")
        sim.require(first == (tp / "second.html").read_bytes(), "r14_html_byte_determinism")
        txt = first.decode("utf-8")
        no_surr = not any(0xD800 <= ord(ch) <= 0xDFFF for ch in txt)
        sim.require(
            "Bad?Title" in txt and "Bad?Label" in txt and no_surr, "r14_html_surrogate_safe"
        )


def check_r14_audit_regressions(sim: Simulation) -> None:
    _check_r14_paired_limits(sim)
    _check_r14_paired_magnitude(sim)
    _check_r14_decompose(sim)
    _check_r14_unscored_arm(sim)
    _check_r14_muster_rows(sim)
    _check_r14_cda(sim)
    _check_r14_shell(sim)
    _check_r14_timeline(sim)
    _check_r14_merge_cda(sim)
    _check_r14_html(sim)
