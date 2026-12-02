from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Iterable, Sequence
from copy import deepcopy
from dataclasses import dataclass
from itertools import accumulate, pairwise
from pathlib import Path
from random import Random
from typing import Any

from evallab.evidence import _seat_rl_trainers as trainers
from evallab.evidence.seat_credit_rl import (
    CreditInputError,
    canonical_jsonl,
    canonical_sha256,
    causal_step_weights,
    enrich_trainer_rows,
    leave_one_seat_out,
)
from evallab.sim.engine import Simulation

_SEATS = ("p1", "p2", "p3")
_FROZEN_SEAT = "p3"
_REWARD_FIELD = {"superset": "team_reward", "prime-rl": "team_reward", "c3": "leaf_reward",
                 "drmas-verl": "episode_rewards"}
_TOLERANCE = 1e-9
_HOSTILE_REWARDS = (True, False, float("nan"), float("inf"), float("-inf"), "0.5", None, 1e300, 10**400, [0.5])

Rows = list[dict[str, Any]]
ReadRows = Sequence[dict[str, Any]]
Results = dict[str, tuple[Rows, ReadRows]]


@dataclass(frozen=True, slots=True)
class _Corpus:
    chats: Rows
    rows: Rows
    events: dict[str, Rows]
    ends: dict[str, list[int]]
    counterfactuals: dict[str, dict[str, float]]
    variant_b: frozenset[str]


def _message(role: str, step_id: int, world_seq: int, loss: int, sampled: int) -> dict[str, Any]:
    return {"role": role, "content": f"{role}:{step_id}", "loss_mask": loss, "sampled_mask": sampled,
            "trainable": loss == 1, "step_id": step_id, "world_seq": world_seq,
            "turn_action_class": "world_act" if world_seq else "tool_only", "unread_peer_msgs": 0, "causal_flags": []}


def _event(seq: int, actor: str | None, accepted: bool) -> dict[str, Any]:
    return {"source_format": "olam_events", "seq": seq, "actor": actor,
            "kind": "world_action" if actor else "setup", "accepted": accepted,
            "recipients": [], "fetched_msg_ids": [], "files": [], "detail": {}}


def _play(rng: Random) -> tuple[Rows, dict[str, list[list[int]]]]:
    events = [_event(1, None, True)]
    steps: dict[str, list[list[int]]] = {seat: [] for seat in _SEATS}
    for round_index in range(rng.randint(3, 6)):
        for seat in _SEATS:
            seqs: list[int] = []
            for _ in range(1 if round_index == 0 else rng.choice((0, 1, 1, 2))):
                seqs.append(len(events) + 1)
                events.append(_event(seqs[-1], seat, round_index == 0 or rng.random() < 0.85))
            steps[seat].append(seqs)
    return events, steps


def _chat(task: str, episode_id: str, variant: str, reward: float, seat: str,
          steps: list[list[int]], setup: Rows) -> dict[str, Any]:
    trainable = seat != _FROZEN_SEAT
    messages = [_message("system", 0, 0, 0, 0), _message("user", 1, 0, 0, 0), _message("assistant", 2, 0, 0, 0)]
    messages[0]["content"] = f"system:{variant}"
    for index, seqs in enumerate(steps):
        first = seqs[0] if seqs else 0
        messages.append(_message("assistant", index + 3, first, int(trainable), 1))
        messages.append(_message("tool", index + 3, first, 0, 0))
    row = {"schema_version": "evallab.seat-rl-chat/v1", "episode_id": episode_id, "task_key": task,
           "ecosystem": "olam_seats", "seat_id": seat, "role": "worker", "seat_group_key": episode_id,
           "under_test": trainable, "team_reward": reward, "messages": messages,
           "loss_mask": [message["loss_mask"] for message in messages]}
    own = sorted(seq for seqs in steps for seq in seqs) if trainable else []
    return trainers.canonicalize_trajectory(row, trainable=trainable, group_id=f"{task}:0",
                                            world_event_seqs=own, world_events=setup)


def _envelope(chats: Rows) -> dict[str, Any]:
    first = chats[0]
    return trainers.canonicalize_episode({
        "schema_version": "evallab.seat-rl-episode/v1", "episode_id": first["episode_id"],
        "task_key": first["task_key"], "ecosystem": first["ecosystem"], "team_reward": first["team_reward"],
        "trainable_seats": [row["seat_id"] for row in chats if row["trainable"]],
        "frozen_seats": [row["seat_id"] for row in chats if not row["trainable"]], "trajectories": chats,
    })


def _build_corpus(rng: Random, grouped: bool) -> _Corpus:
    plans = [("alpha", index, "AB"[index % 2], round(0.1 + 0.15 * index + 0.05 * rng.random(), 6))
             for index in range(rng.randint(4, 6))]
    variant_b = frozenset(f"alpha-e{index}:{seat}" for _, index, variant, _ in plans
                          if variant == "B" for seat in _SEATS)
    flat_reward = rng.choice((0.1, 0.7, 1.0, 0.0))
    plans.extend(("beta", index, "A", flat_reward) for index in range(3))
    plans.append(("gamma", 0, "A", round(rng.random(), 6)))
    corpus = _Corpus([], [], {}, {}, {}, variant_b)
    for task, index, variant, reward in plans:
        episode_id = f"{task}-e{index}"
        events, steps = _play(rng)
        corpus.events[episode_id] = events
        chats = [_chat(task, episode_id, variant, reward, seat, steps[seat], events[:1]) for seat in _SEATS]
        for row in chats:
            corpus.ends[row["traj_uid"]] = list(accumulate((max([0, *seqs]) for seqs in steps[row["seat_id"]]), max))
            if row["trainable"]:
                pair = {"ablated_reward": round(reward * rng.random(), 6)}
                if row["seat_id"] == "p1":
                    pair["solo_reward"] = round(reward * rng.random(), 6)
                corpus.counterfactuals[row["traj_uid"]] = pair
        corpus.chats.extend(chats)
        corpus.rows.extend([_envelope(chats)] if grouped else chats)
    return corpus


def _flatten(rows: Iterable[dict[str, Any]]) -> Rows:
    return [unit for row in rows for unit in (row, *row.get("trajectories", ()))]


def _hexes(values: Iterable[float]) -> list[str]:
    return [float(value).hex() for value in values]


def _enrich(sim: Simulation, rows: Rows, target: str, events: dict[str, Rows],
            pairs: dict[str, dict[str, float]]) -> ReadRows:
    inputs = rows, events, pairs
    before = deepcopy(inputs)
    result = enrich_trainer_rows(rows, target=target, world_events=events, counterfactuals=pairs)
    sim.require(inputs == before, "credit_enrichment_inputs_not_mutated")
    return result


def _raises(error: type[Exception], call: Callable[..., Any], *args: Any, **options: Any) -> bool:
    try:
        call(*args, **options)
    except error:
        return True
    return False


def _enrich_rejects(rows: Rows, **options: Any) -> bool:
    return _raises(CreditInputError, enrich_trainer_rows, rows, **options)


def _check_groups(sim: Simulation, units: Rows, mode: str, reward_field: str) -> tuple[int, int]:
    groups: dict[tuple[str, ...], Rows] = {}
    for unit in units:
        key = ((unit["adv_group_id"], unit["prefix_history_sha256"], unit["role_id"])
               if mode == "c3" else (unit["group_id"], unit["role_id"]))
        groups.setdefault(key, []).append(unit)
    varied = flat = 0
    for members in groups.values():
        rewards = [unit[reward_field] for unit in members]
        advantages = [unit["advantage"] for unit in members]
        diagnostics = [unit["credit_diagnostics"] for unit in members]
        count = len(members)
        sim.require(all(type(value) is float and math.isfinite(value) for value in advantages),
                    "credit_advantage_finite")
        sim.require(all(row["group_size"] == count and row["grouping_mode"] == mode
                        and min(rewards) <= row["group_mean"] <= max(rewards) for row in diagnostics),
                    "credit_group_diagnostics")
        if min(rewards) == max(rewards):
            flat += 1
            sim.require(not any(advantages) and not any(row["group_std"] for row in diagnostics),
                        "credit_zero_variance_safe")
            continue
        varied += 1
        mean = math.fsum(advantages) / count
        std = math.sqrt(math.fsum(value * value for value in advantages) / count)
        sim.require(abs(mean) <= _TOLERANCE, "credit_group_zero_mean")
        sim.require(abs(std - 1.0) <= _TOLERANCE, "credit_group_unit_std")
        ordered = sorted(zip(rewards, advantages, strict=True))
        sim.require(all(low[1] < high[1] for low, high in pairwise(ordered) if low[0] < high[0]),
                    "credit_advantage_monotone")
    return varied, flat


def _check_prefix_isolation(sim: Simulation, corpus: _Corpus) -> None:
    chats = corpus.chats
    shifted = [{**row, "team_reward": row["team_reward"] + 0.25} if row["traj_uid"] in corpus.variant_b else row
               for row in chats]
    prefixes = {row["prefix_history_sha256"] for row in chats if row["task_key"] == "alpha"}
    sim.require(len(prefixes) == 2 and bool(corpus.variant_b), "credit_prefix_variants_covered")
    for mode, isolated in (("c3", True), ("grpo", False)):
        base = enrich_trainer_rows(chats, mode=mode)
        moved = enrich_trainer_rows(shifted, mode=mode)
        same = all(_hexes((old["advantage"], old["credit_diagnostics"]["group_mean"]))
                   == _hexes((new["advantage"], new["credit_diagnostics"]["group_mean"]))
                   for old, new in zip(base, moved, strict=True)
                   if old["task_key"] == "alpha" and old["traj_uid"] not in corpus.variant_b)
        sim.require(same == isolated, "credit_c3_prefix_isolation" if isolated else "credit_grpo_pools_prefixes")


def _check_permuted_bytes(sim: Simulation, original: ReadRows, moved: ReadRows) -> None:
    before = deepcopy((original, moved))
    by_uid = {row["traj_uid"]: row for row in moved}
    sim.require(len(by_uid) == len(original) == len(moved)
                and by_uid.keys() == {row["traj_uid"] for row in original}, "credit_permutation_members")
    aligned = [by_uid[row["traj_uid"]] for row in original]
    payload = canonical_jsonl(original)
    digest = hashlib.sha256(payload).hexdigest()
    sim.require(canonical_jsonl(aligned) == payload and canonical_sha256(aligned) == canonical_sha256(original)
                == digest, "credit_aligned_permutation_bytes")
    sim.require(canonical_jsonl(moved) != payload and canonical_sha256(moved) != digest,
                "credit_serialization_preserves_sequence_order")
    sim.require((original, moved) == before, "credit_serialization_inputs_not_mutated")


def _seat_weights(episode: dict[str, Any]) -> dict[str, tuple[float, ...]]:
    weights = iter(episode["credit_diagnostics"]["step_weights"])
    by_uid = {child["traj_uid"]: tuple(next(weights) for _ in child["messages"]) for child in episode["trajectories"]}
    assert next(weights, None) is None
    return by_uid


def _check_seat_permutation(sim: Simulation, corpus: _Corpus, target: str, original: ReadRows,
                            events: dict[str, Rows], pairs: dict[str, dict[str, float]]) -> None:
    keep_active_order = sim.seed % 4 == 1
    nested = []
    for row in corpus.rows:
        seats = row["trajectories"]
        assert seats[-1]["seat_id"] == _FROZEN_SEAT and not seats[-1]["trainable"]
        nested.append(_envelope([seats[-1], *seats[:-1]] if keep_active_order else seats[::-1]))
    nested = trainers.adapt_rows(nested, target)
    moved = _enrich(sim, nested, target, events, pairs)
    for source, old, new in zip(nested, original, moved, strict=True):
        sim.require([child["traj_uid"] for child in new["trajectories"]]
                    == [child["traj_uid"] for child in source["trajectories"]], "credit_enrichment_seat_order")
        sim.require(old["advantage"] == new["advantage"] and old["rl_weight"] == new["rl_weight"]
                    and all(new["credit_diagnostics"][key] == value for key, value in old["credit_diagnostics"].items()
                            if key != "step_weights"), "credit_envelope_scalar_permutation")
        if keep_active_order:
            sim.require(_seat_weights(old) == _seat_weights(new), "credit_frozen_seat_position_irrelevant")
        _check_unit(sim, corpus, source, new)
    _check_permuted_bytes(sim, [child for row in original for child in row["trajectories"]],
                          [child for row in moved for child in row["trajectories"]])


def _check_advantages(sim: Simulation, corpus: _Corpus, rng: Random) -> Results:
    results: Results = {}
    events = {key: value[::-1] for key, value in reversed(corpus.events.items())}
    pairs = {key: dict(reversed(value.items())) for key, value in reversed(corpus.counterfactuals.items())}
    for target, reward_field in _REWARD_FIELD.items():
        adapted = trainers.adapt_rows(corpus.rows, target)
        enriched = _enrich(sim, adapted, target, corpus.events, corpus.counterfactuals)
        varied, flat = _check_groups(sim, _flatten(enriched), "c3" if target == "c3" else "grpo", reward_field)
        sim.require(varied > 0 and flat > 0, "credit_group_variance_coverage")
        start = rng.randrange(1, len(adapted))
        moved = [dict(reversed(row.items())) for row in (*adapted[start:], *adapted[:start])]
        shuffled = _enrich(sim, moved, target, events, pairs)
        sim.require([row["traj_uid"] for row in shuffled] == [row["traj_uid"] for row in moved],
                    "credit_enrichment_row_order")
        _check_permuted_bytes(sim, enriched, shuffled)
        if "trajectories" in corpus.rows[0]:
            _check_seat_permutation(sim, corpus, target, enriched, events, pairs)
        results[target] = (adapted, enriched)
    _check_prefix_isolation(sim, corpus)
    return results


def _mutate_future(rng: Random, events: Rows, end: int) -> Rows:
    mutated: Rows = []
    for event in events:
        if event["seq"] <= end:
            mutated.append(event)
        elif rng.random() < 0.7:
            mutated.append({**event, "actor": rng.choice((*_SEATS, "intruder")), "accepted": rng.random() < 0.5})
    last = max(end, events[-1]["seq"])
    mutated.extend(_event(last + offset, "intruder", True) for offset in range(1, rng.randint(2, 5)))
    return mutated


def _check_causality(sim: Simulation, rng: Random, row: dict[str, Any], events: Rows, credit: dict[str, Any]) -> bool:
    weights, turns, ends = credit["step_weights"], credit["active_turns"], credit["step_end_seqs"]
    pick = rng.randrange(len(turns))
    future = causal_step_weights(row, _mutate_future(rng, events, ends[pick]))["step_weights"]
    kept = turns[: pick + 1]
    sim.require(_hexes(weights[turn] for turn in kept) == _hexes(future[turn] for turn in kept),
                "credit_causal_non_anticipation")
    sim.require(math.fsum(future) == 1.0, "credit_weight_conservation_after_mutation")
    loss = list(row["loss_mask"])
    loss[turns[pick]] = 0
    partial = causal_step_weights({**row, "loss_mask": loss}, events)
    sim.require(partial["step_weights"][turns[pick]] == 0.0
                and math.fsum(partial["step_weights"]) == 1.0 == partial["rl_weight"],
                "credit_partial_mask_conservation")
    silent = causal_step_weights({**row, "loss_mask": [0] * len(loss)}, events)
    sim.require(silent["rl_weight"] == 0.0 and not any(silent["step_weights"]), "credit_fully_masked_zero")
    past = [event for event in events if event["seq"] > ends[0] or event["actor"] in (None, row["role_id"])]
    if len(past) == len(events):
        return False
    relaxed = causal_step_weights(row, past)["step_weights"]
    sim.require(weights[turns[0]] < relaxed[turns[0]], "credit_past_peer_event_sensitivity")
    return True


def _check_disordered_turns(sim: Simulation, rng: Random) -> None:
    offset = rng.randrange(32)
    a, b, c, d = (offset + index for index in (2, 4, 6, 8))
    row = _chat("disorder", "disorder-e0", "A", 1.0, "p1", [[a], [b], [c], [d]], [])
    for message in row["messages"][3:]:
        message["world_seq"] = (b, a, a, d)[message["step_id"] - 3]
    row["messages"].append(_message("assistant", 7, 0, 0, 0))
    row["loss_mask"].append(0)
    row["sampled_mask"].append(0)
    events = [_event(seq, "p1", True) for seq in (a, b, c, d)]
    events.extend(_event(seq, "p2", True) for seq in (a - 1, c + 1))
    flagged = deepcopy(row)
    for message in flagged["messages"][3:]:
        message.update(unread_peer_msgs=3, causal_flags=["batch_blind_act", "unread_peer_msgs"])
        if not message["loss_mask"]:
            message["world_seq"] = d + 10
    flagged["messages"][-1]["causal_flags"].append("copied_context")
    future = [_event(d + 1, "p2", True), *reversed(events)]
    inputs = row, flagged, events, future
    before = deepcopy(inputs)
    credit = causal_step_weights(row, events)
    sim.require(credit["step_end_seqs"] == [b, b, c, d] and credit["causal_prefix_seq"] == d,
                "credit_disordered_duplicate_turn_frontier")
    sim.require(causal_step_weights(flagged, future) == credit, "credit_unread_metadata_no_future_leak")
    for target in _REWARD_FIELD:
        adapted = trainers.adapt_rows([flagged], target)
        unit, = _enrich(sim, adapted, target, {row["episode_id"]: future}, {})
        sim.require(unit["credit_diagnostics"]["step_weights"] == tuple(credit["step_weights"])
                    and unit["credit_diagnostics"]["causal_prefix_seq"] == d
                    and unit["messages"] == flagged["messages"], "credit_trainer_causal_frontier")
    sim.require(inputs == before, "credit_causal_inputs_not_mutated")


def _check_step_weights(sim: Simulation, corpus: _Corpus, rng: Random) -> None:
    sensitive = 0
    for row in corpus.chats:
        events = corpus.events[row["episode_id"]]
        credit = causal_step_weights(row, events)
        weights, turns = credit["step_weights"], credit["active_turns"]
        ends = corpus.ends[row["traj_uid"]]
        sim.require(len(weights) == len(row["messages"]), "credit_weight_alignment")
        if not row["trainable"]:
            sim.require(not turns and not any(weights) and credit["rl_weight"] == 0.0, "credit_nontrainable_masked")
            continue
        sim.require(turns == [index for index, flag in enumerate(row["loss_mask"]) if flag == 1]
                    and len(turns) >= 3, "credit_active_turns")
        sim.require(math.fsum(weights) == 1.0 and credit["rl_weight"] == 1.0, "credit_weight_conservation")
        sim.require(all((weight > 0.0) == (index in turns) for index, weight in enumerate(weights)),
                    "credit_masked_turn_zero_weight")
        sim.require(credit["step_end_seqs"] == ends and credit["causal_prefix_seq"] == ends[-1],
                    "credit_step_end_seq_truth")
        sensitive += int(_check_causality(sim, rng, row, events, credit))
    sim.require(sensitive > 0, "credit_past_sensitivity_covered")


def _edge_chat(sim: Simulation, task: str, index: int, shape: str,
               reward: float) -> tuple[dict[str, Any], Rows, tuple[float, ...]]:
    active = shape in ("active", "rejected")
    accepted = shape != "rejected"
    events = [] if shape == "empty" else [_event(1, "external", False), _event(2, "p1", accepted),
                                          _event(4, "p1", accepted)]
    steps = [[2], [4]] if events else []
    row = _chat(task, f"{task}-e{index}", "A", reward, "p1", steps, [])
    if not active:
        row["messages"] = [] if shape == "empty" else [
            {**message, "loss_mask": 0, "trainable": False} for message in row["messages"]]
        row["loss_mask"] = [0] * len(row["messages"])
        trainers.canonicalize_trajectory(row, trainable=True, group_id=row["group_id"],
                                         world_event_seqs=row["world_event_seqs"], world_events=[])
    weights = (0.0, 0.0, 0.0, 4 / 7, 0.0, 1 - 4 / 7, 0.0) if active else (0.0,) * len(row["messages"])
    sim.require(causal_step_weights(row, events) == {
        "step_weights": list(weights), "active_turns": [3, 5] if active else [],
        "step_end_seqs": [2, 4] if active else [], "causal_prefix_seq": 4 if active else 0,
        "rl_weight": float(active),
    }, "credit_edge_causal_exact")
    return row, events, weights


def _check_edge_trajectories(sim: Simulation, rng: Random) -> None:
    plans = (((-0.0, 0.0), 0.0, 0.0), ((0.0, 1e-12), 0.5e-12, 0.0),
             ((0.0, 2.0**-39), 2.0**-40, 2.0**-40), ((-1e6, 1e6), 0.0, 1e6))
    rows: Rows = []
    events: dict[str, Rows] = {}
    pairs: dict[str, dict[str, float]] = {}
    expected: dict[str, tuple[float, float, dict[str, Any]]] = {}
    for shape in ("empty", "masked", "active", "rejected"):
        for case, (rewards, mean, std) in enumerate(plans):
            for index, reward in enumerate(rewards):
                chat, log, weights = _edge_chat(sim, f"edge-{shape}-{case}", index, shape, reward)
                episode = _envelope([chat])
                rows.append(episode if sim.seed % 2 else chat)
                events[chat["episode_id"]] = log
                for unit, ablated, solo in ((chat, -1e6 if index == 0 else None, None),
                                            (episode, 1e6 if index == 1 else None, -0.0 if index == 1 else None)):
                    uid = unit["traj_uid"]
                    if ablated is not None:
                        pairs[uid] = {"ablated_reward": ablated}
                        if solo is not None:
                            pairs[uid]["solo_reward"] = solo
                    expected[uid] = reward, ((-1.0, 1.0)[index] if std else 0.0), {
                        "group_size": 2, "group_mean": mean, "group_std": std, "step_weights": weights,
                        "causal_prefix_seq": 4 if any(weights) else 0,
                        "counterfactual_credit": None if ablated is None else reward - ablated,
                        "team_uplift": None if solo is None else reward - solo,
                    }
    rng.shuffle(rows)
    for target, field in _REWARD_FIELD.items():
        units = _enrich(sim, trainers.adapt_rows(rows, target), target, events, pairs)
        for unit, source in zip(_flatten(units), _flatten(rows), strict=True):
            reward, advantage, diagnostics = expected[source["traj_uid"]]
            diag = unit["credit_diagnostics"]
            sim.require(unit["traj_uid"] == source["traj_uid"] and unit[field].hex() == float(reward).hex()
                        and unit["advantage"] == advantage, "credit_edge_advantage_exact")
            sim.require(diag == {**diagnostics, "grouping_mode": "c3" if target == "c3" else "grpo"}
                        and unit["rl_weight"] == float(any(diagnostics["step_weights"])), "credit_edge_diagnostics_exact")
            child = source["trajectories"][0] if "trajectories" in source else source
            for mask, weight in zip(child["loss_mask"], diag["step_weights"], strict=True):
                effective = unit["advantage"] * weight
                sim.require(math.isfinite(effective) and (mask == 1 or effective == 0.0),
                            "credit_masked_effective_advantage_zero")
        sim.note(credit_edge_target=target, credit_edge_sha256=canonical_sha256(units))


def _check_unit(sim: Simulation, corpus: _Corpus, source: dict[str, Any], unit: dict[str, Any]) -> None:
    diagnostics = unit["credit_diagnostics"]
    weights = diagnostics["step_weights"]
    messages = unit["messages"] if "messages" in unit else [
        message for trajectory in unit["trajectories"] for message in trajectory["messages"]]
    flags = [unit["trainable"] and message["loss_mask"] == 1 for message in messages]
    sim.require(unit["rl_weight"] == (1.0 if any(flags) else 0.0) == math.fsum(weights), "credit_rl_weight_mask")
    sim.require(len(weights) == len(flags)
                and all((weight > 0.0) == flag for weight, flag in zip(weights, flags, strict=True)),
                "credit_step_weight_mask")
    sim.require(all(unit[key] == value for key, value in source.items()
                    if key not in ("advantage", "rl_weight", "trajectories")), "credit_preserves_trainer_fields")
    pair = corpus.counterfactuals.get(unit["traj_uid"])
    team = unit["team_reward"]
    credit = None if pair is None else team - pair["ablated_reward"]
    uplift = None if pair is None or "solo_reward" not in pair else team - pair["solo_reward"]
    sim.require(diagnostics["counterfactual_credit"] == credit, "credit_counterfactual_marginal")
    sim.require(diagnostics["team_uplift"] == uplift, "credit_counterfactual_solo_uplift")
    ends = corpus.ends.get(unit["traj_uid"])
    if ends is not None:
        sim.require(diagnostics["causal_prefix_seq"] == (ends[-1] if unit["trainable"] else 0),
                    "credit_causal_prefix_seq")
    sim.require(_raises(TypeError, unit.__setitem__, "advantage", 0.0)
                and _raises(TypeError, diagnostics.__setitem__, "advantage", 0.0), "credit_rows_immutable")


def _check_enrichment(sim: Simulation, corpus: _Corpus, results: Results, root: Path) -> None:
    for target, (adapted, enriched) in results.items():
        payload = canonical_jsonl(enriched)
        path = root / f"{target}.jsonl"
        path.write_bytes(payload)
        again = _enrich(sim, adapted, target, corpus.events, corpus.counterfactuals)
        digest = hashlib.sha256(payload).hexdigest()
        sim.require(path.read_bytes() == canonical_jsonl(again) and canonical_sha256(again) == digest,
                    "credit_canonical_determinism")
        sim.note(credit_target=target, credit_sha256=digest)
        for source, unit in zip(_flatten(adapted), _flatten(enriched), strict=True):
            _check_unit(sim, corpus, source, unit)
    plans: list[tuple[float, dict[str, float], float | None]] = [(-1e6, {"p2": 1e6}, 1e-12), (-0.0, {}, None)]
    for row in corpus.chats[:: len(_SEATS)]:
        seats = {seat: corpus.counterfactuals[f"{row['episode_id']}:{seat}"]["ablated_reward"] for seat in ("p2", "p1")}
        plans.append((row["team_reward"], seats, None))
    for team, seats, solo in plans:
        before = deepcopy(seats)
        credits = leave_one_seat_out(team, seats, solo)
        sim.require(list(credits) == sorted(before) and seats == before and credits == {
            seat: {"team_reward": team, "ablated_reward": ablated, "counterfactual_credit": team - ablated,
                   "solo_reward": solo, "team_uplift": None if solo is None else team - solo}
            for seat, ablated in before.items()}, "credit_leave_one_seat_out")


def _check_structure_rejection(sim: Simulation, corpus: _Corpus) -> None:
    chats = corpus.chats
    row = chats[0]
    variants: Rows = [
        {**row, "world_event_seqs": [2, 2]}, {**row, "world_event_seqs": [True]},
        {**row, "loss_mask": [2] * len(row["loss_mask"])}, {**row, "loss_mask": row["loss_mask"][:-1]},
        {**row, "trainable": 1}, {**row, "role_id": ""}, {**row, "group_id": None},
        {**row, "trajectories": [{"trajectories": []}]},
    ]
    for variant in variants:
        sim.require(_enrich_rejects([variant, *chats[1:]]), "credit_hostile_structure_rejected")
    for seq in (True, -1, 1.5):
        messages = [{**msg, "world_seq": seq} if msg["loss_mask"] else msg for msg in row["messages"]]
        sim.require(_raises(CreditInputError, causal_step_weights, {**row, "messages": messages}),
                    "credit_hostile_turn_seq_rejected")
        sim.require(_enrich_rejects(chats, world_events={row["episode_id"]: [{"seq": seq, "actor": "p2"}]}),
                    "credit_hostile_world_event_rejected")
    sim.require(_enrich_rejects([{**row, "prefix_history_sha256": ""}, *chats[1:]], mode="c3"),
                "credit_c3_prefix_required")
    sim.require(_enrich_rejects(chats, max_rows=len(chats) - 1), "credit_row_cap_enforced")
    sim.require(_enrich_rejects(chats, max_group_rows=1), "credit_group_cap_enforced")
    sim.require(_enrich_rejects(chats, target="skyrl") and _enrich_rejects(chats, mode="bogus"),
                "credit_unsupported_option_rejected")
    sim.require(not _enrich_rejects(chats), "credit_clean_rows_accepted")
    for team, seats, solo in ((True, {"p1": 0}, None), (0, {"": 0}, None), (0, {"p1": math.inf}, None),
                              (0, {"p1": 0}, math.nan), (0, [], None)):
        sim.require(_raises(CreditInputError, leave_one_seat_out, team, seats, solo), "credit_hostile_ablation_rejected")


def _check_rejection(sim: Simulation, corpus: _Corpus, results: Results, rng: Random) -> None:
    for target, (adapted, _) in results.items():
        victim = rng.choice(adapted)
        mask = {"prime-rl": "mask", "drmas-verl": "active_masks"}.get(target, "loss_mask")
        seat = victim["trajectories"][-1] if "trajectories" in victim else victim
        broken = {**seat, mask: [0.5, *seat[mask][1:]]}
        sim.require(_enrich_rejects([broken], target=target), "credit_hostile_trainer_mask_rejected")
        for hostile in _HOSTILE_REWARDS:
            poisoned = [victim, {**victim, _REWARD_FIELD[target]: hostile}]
            before = deepcopy(poisoned)
            sim.require(_enrich_rejects(poisoned, target=target), "credit_hostile_reward_rejected")
            sim.require(poisoned == before, "credit_rejection_leaves_inputs")
    uid = corpus.chats[0]["traj_uid"]
    for hostile in _HOSTILE_REWARDS:
        pairs: list[dict[str, Any]] = [{"ablated_reward": hostile}]
        if hostile is not None:
            pairs.append({"ablated_reward": 0.5, "solo_reward": hostile})
        for pair in pairs:
            sim.require(_enrich_rejects(corpus.chats, counterfactuals={uid: pair}),
                        "credit_hostile_counterfactual_rejected")
    sim.require(_enrich_rejects(corpus.chats, counterfactuals={uid: {"solo_reward": 0.5}}),
                "credit_counterfactual_pair_required")
    _check_structure_rejection(sim, corpus)


class CreditRlSimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        self.sim = sim
        self.root = root
        self.rng = Random(sim.seed ^ 0xC4ED17A1)

    def run(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        start = self.sim.step
        corpus = _build_corpus(self.rng, grouped=self.sim.seed % 2 == 1)
        self.sim.begin("credit_group_advantages", rows=len(corpus.rows), chats=len(corpus.chats))
        results = _check_advantages(self.sim, corpus, self.rng)
        self.sim.begin("credit_causal_step_weights", episodes=len(corpus.events))
        _check_step_weights(self.sim, corpus, self.rng)
        _check_disordered_turns(self.sim, self.rng)
        self.sim.begin("credit_enrichment_determinism", targets=len(results))
        _check_enrichment(self.sim, corpus, results, self.root)
        _check_edge_trajectories(self.sim, self.rng)
        self.sim.begin("credit_hostile_rejection", hostile=len(_HOSTILE_REWARDS))
        _check_rejection(self.sim, corpus, results, self.rng)
        self.sim.require(self.sim.step - start == 4, "credit_four_step_budget")
