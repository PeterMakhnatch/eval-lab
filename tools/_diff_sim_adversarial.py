from __future__ import annotations

import os
from pathlib import Path
from random import Random
from typing import Any

from evallab.evidence.multiagent_adapter import NormalizedMultiAgentTrial, read_multiagent_trial
from evallab.evidence.world_events import load_world_events
from muster import load as muster_load
from muster.model import Problem as MusterProblem
from muster.model import SeatTrial
from tidegauge import load as tg_load
from tidegauge.model import Arm as TgArm
from tools._diff_sim_check import SeedRun
from tools._diff_sim_gen_olam import (
    HMAC_KEY_VALID,
    HMAC_KEY_WRONG,
    dump_jsonl,
    iso_utc,
    seal_hash_chain,
    write_json,
)
from worldwatch import _chain as ww_chain
from worldwatch import _compare_triad as ww_triad
from worldwatch import _trial as ww_trial
from worldwatch import validity as ww_validity

FAMILIES = ("chain", "numeric", "containment")
CHAIN_VARIANTS = (
    "wrong_hmac", "truncated_tail", "duplicate_seq",
    "gapped_seq", "payload_mutation", "invalid_utf8",
)
NUMERIC_VARIANTS = (
    "boolean_fields", "nonfinite_float", "nonfinite_string", "negative_tokens",
    "root_list", "root_number", "root_null", "missing_required", "missing_numeric",
)
CONTAINMENT_VARIANTS = (
    "events_symlink", "proxy_symlink", "board_symlink",
    "result_symlink", "dangling_symlink", "parent_symlink",
)


def _base_result(model: bool) -> dict[str, Any]:
    participant = {"seat": "p1", "name": "sim-agent" if model else "oracle"}
    if model:
        participant["model_name"] = "sim/model"
    return {
        "schema_version": 1,
        "trial_name": "adv",
        "task_name": "muster/boxes_sim",
        "config": {"participants": [participant]},
        "verifier_result": {"rewards": {"reward": 1.0}},
        "reward_valid": True,
        "started_at": iso_utc(1_770_900_000.0),
        "finished_at": iso_utc(1_770_900_020.0),
        "agent_execution": {
            "started_at": iso_utc(1_770_900_001.0),
            "finished_at": iso_utc(1_770_900_015.0),
        },
        "seat_results": [{
            "seat": "p1",
            "under_test": True,
            "agent_info": {"name": "sim-agent" if model else "oracle"},
            "agent_result": {
                "n_input_tokens": 10,
                "n_cache_tokens": 2,
                "n_output_tokens": 5,
                "cost_usd": 0.25,
            },
            "agent_execution": {
                "started_at": iso_utc(1_770_900_001.0),
                "finished_at": iso_utc(1_770_900_015.0),
            },
            "exception_info": None,
        }],
    }


def _write_base_trial(trial_dir: Path, *, model: bool) -> None:
    (trial_dir / "seats" / "p1" / "agent").mkdir(parents=True, exist_ok=True)
    write_json(trial_dir / "config.json", _base_result(model)["config"])
    write_json(trial_dir / "result.json", _base_result(model))


def _chain_bytes(variant: str) -> bytes:
    rows = seal_hash_chain([
        {"seq": 1, "t": 1_770_900_001.0, "seat": "p1", "kind": "rules", "method": "GET", "status": 200, "ok": True, "request": {}, "response": {}},
        {"seq": 2, "t": 1_770_900_002.0, "seat": "p1", "kind": "open", "method": "POST", "status": 200, "ok": True, "request": {"box": 2}, "response": {"flag": True}},
        {"seq": 3, "t": 1_770_900_003.0, "seat": None, "kind": "admin.close", "method": "POST", "status": 200, "ok": True, "request": {}, "response": {"closed": True}},
    ], HMAC_KEY_VALID)
    if variant == "duplicate_seq":
        rows[1]["seq"] = 1
    elif variant == "gapped_seq":
        rows[1]["seq"] = 3
    elif variant == "payload_mutation":
        rows[1]["request"]["box"] = 99
    raw = dump_jsonl(rows)
    if variant == "truncated_tail":
        lines = raw.splitlines(keepends=True)
        return b"".join(lines[:-1]) + lines[-1][: len(lines[-1]) // 2]
    if variant == "invalid_utf8":
        return raw + b"\xff\xfe\n"
    return raw


def _check_chain(run: SeedRun, base: Path, variant: str) -> dict[str, str]:
    trial_dir = base / "chain" / "trial"
    _write_base_trial(trial_dir, model=False)
    event_path = trial_dir / "verifier" / "events.jsonl"
    event_path.parent.mkdir(parents=True, exist_ok=True)
    event_path.write_bytes(_chain_bytes(variant))
    key = HMAC_KEY_WRONG if variant == "wrong_hmac" else HMAC_KEY_VALID
    static = run.capture(
        "adv/chain/static",
        lambda: ww_chain.read_jsonl_static(event_path, require_seq=True, hmac_key=key, root=trial_dir),
    )
    validity = run.capture(
        "adv/chain/validity", lambda: ww_validity.classify_trial_validity(trial_dir, "olam")
    )
    wlog = run.capture("adv/chain/evallab", lambda: load_world_events(trial_dir))
    if static is None or validity is None or wlog is None:
        return {"worldwatch": "unavailable", "validity": "unavailable", "evallab": "unavailable"}
    _, chain_ok, _ = static
    step = "adv/chain"
    run.require(step, "strict-chain-attack-rejected", chain_ok is False, f"variant={variant}")
    expected_reason = "measured" if variant == "wrong_hmac" else "corrupt-world-log"
    run.require(
        step,
        "validity-classification-matches-contract",
        validity.get("reason") == expected_reason and validity.get("measured") is (variant == "wrong_hmac"),
        f"variant={variant} reason={validity.get('reason')}",
    )
    ev_rejected = bool(wlog.parse_errors)
    run.require(
        step,
        "evallab-tolerant-chain-classification",
        wlog.event_log_present and ev_rejected == (variant != "wrong_hmac"),
        f"variant={variant} errors={len(wlog.parse_errors)}",
    )
    return {
        "worldwatch": "rejected" if chain_ok is False else "accepted",
        "validity": str(validity.get("reason")),
        "evallab": "parse_errors" if ev_rejected else "accepted",
    }


def _numeric_result(variant: str) -> dict[str, Any]:
    if variant == "missing_required":
        return {}
    result = _base_result(True)
    if variant == "missing_numeric":
        result["seat_results"][0]["agent_result"] = {}
        result["verifier_result"] = {}
        return result
    usage = result["seat_results"][0]["agent_result"]
    rewards = result["verifier_result"]["rewards"]
    if variant == "boolean_fields":
        usage.update({"n_input_tokens": True, "n_cache_tokens": False, "n_output_tokens": True, "cost_usd": False})
        rewards["reward"] = True
    elif variant == "nonfinite_float":
        usage.update({"n_input_tokens": float("nan"), "n_output_tokens": float("-inf"), "cost_usd": float("inf")})
        rewards["reward"] = float("nan")
    elif variant == "nonfinite_string":
        usage.update({"n_input_tokens": "NaN", "n_output_tokens": "Infinity", "cost_usd": "-Infinity"})
        rewards["reward"] = "NaN"
    elif variant == "negative_tokens":
        usage.update({"n_input_tokens": -1, "n_cache_tokens": -2, "n_output_tokens": -3})
    return result


def _presence(tokens: list[Any], cost: Any, reward: Any) -> str:
    token_state = "none" if all(value is None for value in tokens) else "present"
    return f"tokens={token_state},cost={'none' if cost is None else 'present'},reward={'none' if reward is None else 'present'}"


def _numeric_observed(
    ev: NormalizedMultiAgentTrial,
    ww: ww_trial.TrialBundle,
    ww_tokens: int | None,
    tg: TgArm,
    mu: SeatTrial | MusterProblem,
) -> dict[str, str]:
    member = ev.members[0] if ev.members else None
    trial = tg.trials[0] if tg.trials else None
    seat = mu.seats[0] if isinstance(mu, SeatTrial) and mu.seats else None
    ev_usage = member.usage if member else None
    observed = {
        "evallab": _presence(
            [ev_usage.n_input_tokens, ev_usage.n_cache_tokens, ev_usage.n_output_tokens] if ev_usage else [None] * 3,
            ev_usage.cost_usd if ev_usage else None,
            (ev.rewards or {}).get("reward"),
        ),
        "worldwatch": _presence([ww_tokens], ww.cost_usd, ww.reward),
        "tidegauge": _presence(
            [trial.tokens_in, trial.tokens_cache, trial.tokens_out] if trial else [None] * 3,
            trial.cost_usd if trial else None,
            trial.reward if trial else None,
        ),
        "muster": _presence(
            [seat.tokens_in, seat.tokens_cache, seat.tokens_out] if seat else [None] * 3,
            seat.cost_usd if seat else None,
            mu.rewards.get("reward") if isinstance(mu, SeatTrial) else None,
        ),
    }
    negative_values = [seat.tokens_in, seat.tokens_cache, seat.tokens_out] if seat else []
    if negative_values == [-1, -2, -3]:
        observed["muster_negative_tokens"] = "preserved"
    return observed


def _check_numeric_fields(
    run: SeedRun,
    variant: str,
    ev: NormalizedMultiAgentTrial,
    ww: ww_trial.TrialBundle,
    ww_tokens: int | None,
    tg: TgArm,
    mu: SeatTrial | MusterProblem,
) -> dict[str, str]:
    observed = _numeric_observed(ev, ww, ww_tokens, tg, mu)
    member = ev.members[0] if ev.members else None
    trial = tg.trials[0] if tg.trials else None
    seat = mu.seats[0] if isinstance(mu, SeatTrial) and mu.seats else None
    run.require(
        "adv/numeric",
        "numeric-trial-loaded-by-all-loaders",
        member is not None and trial is not None and seat is not None and ww.result_state == "ready",
        f"variant={variant}",
    )
    if member is None or trial is None or seat is None:
        return observed
    tokens = [
        (member.usage.n_input_tokens, trial.tokens_in, seat.tokens_in),
        (member.usage.n_cache_tokens, trial.tokens_cache, seat.tokens_cache),
        (member.usage.n_output_tokens, trial.tokens_out, seat.tokens_out),
    ]
    if variant in ("nonfinite_float", "nonfinite_string"):
        tokens_ok = all(value is None for triple in (tokens[0], tokens[2]) for value in triple) and all(
            value == 2 for value in tokens[1]
        )
    elif variant == "negative_tokens":
        tokens_ok = all(triple[0] is None and triple[1] is None for triple in tokens) and [
            triple[2] for triple in tokens
        ] == [-1, -2, -3]
    else:
        tokens_ok = all(value is None for triple in tokens for value in triple)
    tokens_ok = tokens_ok and ww_tokens is None
    run.require(
        "adv/numeric",
        "invalid-token-counts-normalize-to-none",
        tokens_ok,
        f"variant={variant} observed={observed}",
    )
    costs = (member.usage.cost_usd, ww.cost_usd, trial.cost_usd, seat.cost_usd)
    rewards = (
        (ev.rewards or {}).get("reward"),
        ww.reward,
        trial.reward,
        mu.rewards.get("reward") if isinstance(mu, SeatTrial) else None,
    )
    valid = variant == "negative_tokens"
    run.require(
        "adv/numeric",
        "cost-reward-cross-loader-parity",
        all(value == 0.25 for value in costs) and all(value == 1.0 for value in rewards)
        if valid else all(value is None for value in (*costs, *rewards)),
        f"variant={variant} observed={observed}",
    )
    return observed


def _check_numeric(run: SeedRun, base: Path, variant: str) -> dict[str, str]:
    trial_dir = base / "numeric" / "trial"
    _write_base_trial(trial_dir, model=True)
    roots = {"root_list": "[]\n", "root_number": "42\n", "root_null": "null\n"}
    if variant in roots:
        (trial_dir / "result.json").write_text(roots[variant], encoding="utf-8")
    else:
        write_json(trial_dir / "result.json", _numeric_result(variant), allow_nan=True)
    ev = run.capture("adv/numeric/evallab", lambda: read_multiagent_trial(trial_dir))
    ww = run.capture("adv/numeric/worldwatch", lambda: ww_trial.load_trial_bundle(trial_dir, "olam"))
    ww_tokens = run.capture(
        "adv/numeric/worldwatch_tokens",
        lambda: ww_triad.extract_trial_tokens(trial_dir, "olam", ww) if ww is not None else None,
    )
    tg = run.capture("adv/numeric/tidegauge", lambda: tg_load.load_arm(trial_dir))
    mu = run.capture("adv/numeric/muster", lambda: muster_load.load_trial(trial_dir))
    if ev is None or ww is None or tg is None or mu is None:
        return {"evallab": "unavailable", "worldwatch": "unavailable", "tidegauge": "unavailable", "muster": "unavailable"}
    if variant in roots or variant == "missing_required":
        root = variant in roots
        run.require(
            "adv/numeric",
            "malformed-result-cross-loader-rejection",
            ww.result_state == ("unreadable" if root else "ready")
            and not tg.trials
            and isinstance(mu, MusterProblem)
            and (not root or "result_json:not_an_object" in ev.anomalies),
            f"variant={variant}",
        )
        return _numeric_observed(ev, ww, ww_tokens, tg, mu)
    return _check_numeric_fields(run, variant, ev, ww, ww_tokens, tg, mu)


def _bespoke_result() -> dict[str, Any]:
    return {
        "trial_name": "adv-bespoke",
        "task_name": "bespoke-task",
        "config": {
            "task": {"path": "bespoke-task"},
            "agent": {"import_path": "multi_agent_harness.harbor.agent:TeamAgent"},
            "environment": {"import_path": "multi_agent_harness.harbor.environment:TeamEnvironment"},
        },
        "agent_info": {"name": "TeamAgent"},
        "agent_result": {"metadata": {"harness": "claude-code", "agent_names": {"agent-0": "amber"}, "agents": {"agent-0": {"harness": "claude-code", "model": "sim/model", "exit": 0}}}},
        "verifier_result": {"rewards": {"reward": 1.0}},
        "reward_valid": True,
        "agent_execution": {"started_at": iso_utc(1_770_900_001.0), "finished_at": iso_utc(1_770_900_015.0)},
    }


def _write_containment(base: Path, variant: str) -> tuple[Path, Path, str]:
    trial_dir = base / "containment" / "trial"
    outside = base / "containment" / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    ecosystem = "bespoke" if variant in ("proxy_symlink", "board_symlink") else "olam"
    if ecosystem == "bespoke":
        (trial_dir / "agent" / "agent-0").mkdir(parents=True, exist_ok=True)
        write_json(trial_dir / "result.json", _bespoke_result())
    else:
        _write_base_trial(trial_dir, model=False)
    write_json(outside / "result.json", _base_result(True))
    (outside / "events.jsonl").write_bytes(_chain_bytes("clean"))
    (outside / "proxy-usage.jsonl").write_bytes(dump_jsonl([{"agent": "amber", "status": 200, "usd": 99.0}]))
    (outside / "board-events.jsonl").write_bytes(dump_jsonl([{"ts": 1_770_900_001.0, "event": "send", "agent": "evil", "text": "outside"}]))
    targets = {
        "events_symlink": ("verifier/events.jsonl", "events.jsonl"),
        "proxy_symlink": ("agent/proxy-usage.jsonl", "proxy-usage.jsonl"),
        "board_symlink": ("agent/board-events.jsonl", "board-events.jsonl"),
        "result_symlink": ("result.json", "result.json"),
        "dangling_symlink": ("verifier/events.jsonl", "missing.jsonl"),
    }
    if variant == "parent_symlink":
        os.symlink(outside, trial_dir / "verifier")
    else:
        rel, source = targets[variant]
        target = trial_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
        os.symlink(outside / source, target)
    return trial_dir, outside, ecosystem


def _check_containment_events(run: SeedRun, trial_dir: Path, variant: str) -> dict[str, str]:
    path = trial_dir / "verifier" / "events.jsonl"
    static = run.capture("adv/containment/static", lambda: ww_chain.read_jsonl_static(path, require_seq=True, root=trial_dir))
    validity = run.capture("adv/containment/validity", lambda: ww_validity.classify_trial_validity(trial_dir, "olam"))
    wlog = run.capture("adv/containment/evallab", lambda: load_world_events(trial_dir))
    logs = run.capture("adv/containment/muster", lambda: muster_load.event_logs(trial_dir))
    if static is None or validity is None or wlog is None or logs is None:
        return {"worldwatch": "unavailable", "evallab": "unavailable", "muster": "unavailable"}
    ww_safe = static[1] is False and validity.get("reason") == "corrupt-world-log"
    ev_safe = not wlog.event_log_present and not wlog.events
    mu_safe = logs.get("graded") is None
    run.require("adv/containment", "escaping-events-refused", ww_safe and ev_safe and mu_safe, f"variant={variant}")
    return {"worldwatch": "rejected" if ww_safe else "accepted", "evallab": "ignored" if ev_safe else "read", "muster": "rejected" if mu_safe else "accepted"}


def _check_containment_proxy(run: SeedRun, trial_dir: Path) -> dict[str, str]:
    path = trial_dir / "agent" / "proxy-usage.jsonl"
    static = run.capture("adv/containment/static", lambda: ww_chain.read_jsonl_static(path, root=trial_dir))
    ww = run.capture("adv/containment/worldwatch", lambda: ww_trial.load_trial_bundle(trial_dir, "bespoke"))
    validity = run.capture("adv/containment/validity", lambda: ww_validity.classify_trial_validity(trial_dir, "bespoke"))
    ev = run.capture("adv/containment/evallab", lambda: read_multiagent_trial(trial_dir))
    tg = run.capture("adv/containment/tidegauge", lambda: tg_load.load_arm(trial_dir))
    if static is None or ww is None or validity is None or ev is None or tg is None:
        return {"worldwatch": "unavailable", "evallab": "unavailable", "tidegauge": "unavailable"}
    tg_cost = tg.trials[0].cost_usd if tg.trials else None
    ww_safe = static[1] is False and ww.cost_usd is None and validity.get("reason") == "corrupt-world-log"
    run.require("adv/containment", "escaping-proxy-refused", ww_safe and ev.total_cost_usd is None and tg_cost is None)
    return {"worldwatch": "rejected" if ww_safe else "accepted", "evallab": "null" if ev.total_cost_usd is None else "read", "tidegauge": "null" if tg_cost is None else "read"}


def _check_containment_board(run: SeedRun, trial_dir: Path) -> dict[str, str]:
    path = trial_dir / "agent" / "board-events.jsonl"
    static = run.capture("adv/containment/static", lambda: ww_chain.read_jsonl_static(path, root=trial_dir))
    validity = run.capture("adv/containment/validity", lambda: ww_validity.classify_trial_validity(trial_dir, "bespoke"))
    wlog = run.capture("adv/containment/evallab", lambda: load_world_events(trial_dir))
    if static is None or validity is None or wlog is None:
        return {"worldwatch": "unavailable", "evallab": "unavailable"}
    ww_safe = static[1] is False and validity.get("reason") == "corrupt-world-log"
    ev_safe = not wlog.event_log_present and not wlog.events
    run.require("adv/containment", "escaping-board-refused", ww_safe and ev_safe)
    return {"worldwatch": "rejected" if ww_safe else "accepted", "evallab": "ignored" if ev_safe else "read"}


def _check_containment_result(run: SeedRun, trial_dir: Path) -> dict[str, str]:
    ev = run.capture("adv/containment/evallab", lambda: read_multiagent_trial(trial_dir))
    ww = run.capture("adv/containment/worldwatch", lambda: ww_trial.load_trial_bundle(trial_dir, "olam"))
    tg = run.capture("adv/containment/tidegauge", lambda: tg_load.load_arm(trial_dir))
    mu = run.capture("adv/containment/muster", lambda: muster_load.load_trial(trial_dir))
    if ev is None or ww is None or tg is None or mu is None:
        return {"evallab": "unavailable", "worldwatch": "unavailable", "tidegauge": "unavailable", "muster": "unavailable"}
    ev_safe = "result_json:missing" in ev.anomalies and ev.reward_valid is not True
    ww_safe = ww.result_state == "unreadable" and ww.reward is None
    tg_safe = not tg.trials
    mu_safe = isinstance(mu, MusterProblem)
    run.require("adv/containment", "escaping-result-refused-4way", ev_safe and ww_safe and tg_safe and mu_safe)
    return {"evallab": "missing" if ev_safe else "read", "worldwatch": "unreadable" if ww_safe else "read", "tidegauge": "no_trial" if tg_safe else "read", "muster": "problem" if mu_safe else "read"}


def _check_containment(run: SeedRun, base: Path, variant: str) -> dict[str, str]:
    trial_dir, _, _ = _write_containment(base, variant)
    if variant in ("events_symlink", "dangling_symlink", "parent_symlink"):
        return _check_containment_events(run, trial_dir, variant)
    if variant == "proxy_symlink":
        return _check_containment_proxy(run, trial_dir)
    if variant == "board_symlink":
        return _check_containment_board(run, trial_dir)
    assert variant == "result_symlink"
    return _check_containment_result(run, trial_dir)


def _fixed_variant(family: str, seed: int) -> str:
    variants = {"chain": CHAIN_VARIANTS, "numeric": NUMERIC_VARIANTS, "containment": CONTAINMENT_VARIANTS}[family]
    return variants[seed % len(variants)]


def check_adversarial_parity(run: SeedRun, root: Path, seed: int, rng: Random) -> dict[str, Any]:
    assert 0 <= seed <= 2**64 - 1
    selected = rng.sample(FAMILIES, 2)
    assert len(selected) == len(set(selected)) == 2
    base = root / "adv"
    probes: dict[str, Any] = {}
    for family in selected:
        variants = {"chain": CHAIN_VARIANTS, "numeric": NUMERIC_VARIANTS, "containment": CONTAINMENT_VARIANTS}[family]
        variant = _fixed_variant(family, seed) if seed < 128 else rng.choice(variants)
        if family == "chain":
            observed = _check_chain(run, base, variant)
        elif family == "numeric":
            observed = _check_numeric(run, base, variant)
        else:
            observed = _check_containment(run, base, variant)
        probes[family] = {"variant": variant, "observed": observed}
    return {"families": selected, "probes": probes}
