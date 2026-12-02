from __future__ import annotations

import hashlib
import json
import math
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from itertools import pairwise
from typing import Any, NoReturn

SUPPORTED_TRAINERS = frozenset({"superset", "prime-rl", "c3", "drmas-verl"})
GROUPING_MODES = frozenset({"grpo", "c3"})
MAX_ROWS = 200_000
MAX_GROUPS = 100_000
MAX_GROUP_ROWS = 50_000
MAX_SEATS = 4_096
MAX_TURNS = 300_000
MAX_WORLD_EVENTS = 200_000
MAX_ABS_REWARD = 1e9
_ZERO_VARIANCE_SPREAD = 1e-12
_NEUTRAL_SCORE = 0.5
_EXACT_UNIT = 1 << 1074
_REWARD_FIELD = {"superset": "team_reward", "prime-rl": "team_reward", "c3": "leaf_reward",
                 "drmas-verl": "episode_rewards"}
_MASK_FIELD = {"superset": "loss_mask", "prime-rl": "mask", "c3": "loss_mask",
               "drmas-verl": "active_masks"}

Row = Mapping[str, Any]
PeerCache = dict[tuple[str, frozenset[str]], list[int]]


class CreditInputError(ValueError):
    pass


class FrozenRow(dict):
    def _frozen(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError("enriched trainer rows are immutable")

    __setitem__ = _frozen
    __delitem__ = _frozen
    __ior__ = _frozen
    clear = _frozen
    pop = _frozen
    popitem = _frozen
    setdefault = _frozen
    update = _frozen

    def __reduce__(self) -> tuple[Any, ...]:
        return (dict, (dict(self),))


def _reject(reason: str) -> NoReturn:
    raise CreditInputError(reason)


def finite_reward(value: object, name: str = "reward") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _reject(f"{name}_not_number")
    if isinstance(value, float) and not math.isfinite(value):
        _reject(f"{name}_not_finite")
    if abs(value) > MAX_ABS_REWARD:
        _reject(f"{name}_out_of_bounds")
    return float(value)


def _seq(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        _reject(f"{name}_not_sequence_number")
    return value


def _text(row: Row, field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value:
        _reject(f"{field}_missing")
    return value


def _trajectories(row: Row) -> Sequence[Row]:
    trajectories = row.get("trajectories")
    if trajectories is None:
        return ()
    if not isinstance(trajectories, (list, tuple)) or len(trajectories) > MAX_SEATS:
        _reject("trajectories_invalid")
    if any(not isinstance(item, Mapping) or "trajectories" in item for item in trajectories):
        _reject("trajectories_invalid")
    return trajectories


def _sequence(row: Row, field: str) -> Sequence[Any]:
    value = row.get(field)
    if isinstance(value, (list, tuple)):
        return value
    nested = _trajectories(row)
    if not nested:
        _reject(f"{field}_missing")
    flattened: list[Any] = []
    for trajectory in nested:
        part = trajectory.get(field)
        if not isinstance(part, (list, tuple)):
            _reject(f"{field}_missing")
        flattened.extend(part)
    return flattened


def group_key(row: Row, mode: str) -> tuple[str, ...]:
    if mode not in GROUPING_MODES:
        _reject("unsupported_grouping_mode")
    if mode == "c3":
        return (_text(row, "adv_group_id"), _text(row, "prefix_history_sha256"), _text(row, "role_id"))
    return (_text(row, "group_id"), _text(row, "role_id"))


def _group_stats(rewards: list[float]) -> tuple[float, float]:
    assert 0 < len(rewards) <= MAX_GROUP_ROWS
    low, high = min(rewards), max(rewards)
    mean = min(high, max(low, math.fsum(rewards) / len(rewards)))
    if high - low <= _ZERO_VARIANCE_SPREAD * max(1.0, abs(low), abs(high)):
        return mean, 0.0
    variance = math.fsum((reward - mean) ** 2 for reward in rewards) / len(rewards)
    std = math.sqrt(variance)
    assert math.isfinite(mean) and math.isfinite(std) and std > 0.0
    return mean, std


def group_advantages(rows: Sequence[Row], *, mode: str = "grpo", reward_field: str = "team_reward",
                     max_rows: int = MAX_ROWS, max_group_rows: int = MAX_GROUP_ROWS,
                     max_groups: int = MAX_GROUPS) -> list[dict[str, Any]]:
    assert 0 < max_rows <= MAX_ROWS and 0 < max_group_rows <= MAX_GROUP_ROWS
    assert 0 < max_groups <= MAX_GROUPS
    if len(rows) > max_rows:
        _reject("row_cap_exceeded")
    rewards: list[float] = []
    members: dict[tuple[str, ...], list[int]] = {}
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            _reject("row_not_object")
        rewards.append(finite_reward(row.get(reward_field), reward_field))
        bucket = members.setdefault(group_key(row, mode), [])
        bucket.append(index)
        if len(members) > max_groups:
            _reject("group_cap_exceeded")
        if len(bucket) > max_group_rows:
            _reject("group_row_cap_exceeded")
    stats: list[dict[str, Any]] = [{} for _ in rows]
    for bucket in members.values():
        mean, std = _group_stats([rewards[index] for index in bucket])
        for index in bucket:
            advantage = 0.0 if std == 0.0 else (rewards[index] - mean) / std
            assert math.isfinite(advantage)
            stats[index] = {"reward": rewards[index], "advantage": advantage, "group_mean": mean,
                            "group_std": std, "group_size": len(bucket)}
    assert all(stats)
    return stats


def counterfactual_credit(team_reward: object, ablated_reward: object,
                          solo_reward: object = None) -> dict[str, float | None]:
    team = finite_reward(team_reward, "team_reward")
    ablated = finite_reward(ablated_reward, "ablated_reward")
    solo = None if solo_reward is None else finite_reward(solo_reward, "solo_reward")
    credit = team - ablated
    assert math.isfinite(credit)
    return {"team_reward": team, "ablated_reward": ablated, "solo_reward": solo,
            "counterfactual_credit": credit, "team_uplift": None if solo is None else team - solo}


def leave_one_seat_out(team_reward: object, ablated_rewards: Mapping[str, object],
                       solo_reward: object = None) -> dict[str, dict[str, float | None]]:
    if not isinstance(ablated_rewards, Mapping) or len(ablated_rewards) > MAX_SEATS:
        _reject("ablated_rewards_invalid")
    if any(not isinstance(seat, str) or not seat for seat in ablated_rewards):
        _reject("ablated_seat_invalid")
    return {seat: counterfactual_credit(team_reward, ablated_rewards[seat], solo_reward)
            for seat in sorted(ablated_rewards)}


def _own_seqs(row: Row) -> Sequence[int]:
    seqs = row.get("world_event_seqs")
    if not isinstance(seqs, (list, tuple)) or len(seqs) > MAX_WORLD_EVENTS:
        _reject("world_event_seqs_invalid")
    if any(type(seq) is not int or seq <= 0 for seq in seqs):
        _reject("world_event_seqs_invalid")
    if any(left >= right for left, right in pairwise(seqs)):
        _reject("world_event_seqs_unsorted")
    return seqs


def _own_actors(row: Row) -> frozenset[str]:
    nested = _trajectories(row)
    if nested:
        return frozenset(_text(trajectory, "role_id") for trajectory in nested)
    return frozenset({_text(row, "role_id")})


def peer_event_seqs(world_events: Sequence[Row], own_actors: frozenset[str]) -> list[int]:
    if not isinstance(world_events, (list, tuple)) or len(world_events) > MAX_WORLD_EVENTS:
        _reject("world_events_invalid")
    seqs: list[int] = []
    for event in world_events:
        if not isinstance(event, Mapping):
            _reject("world_event_not_object")
        seq = _seq(event.get("seq"), "world_event_seq")
        actor = event.get("actor")
        if not isinstance(actor, str) or not actor or actor in own_actors:
            continue
        if event.get("accepted", True) is not False:
            seqs.append(seq)
    seqs.sort()
    return seqs


def _end_seqs(starts: list[int], own: Sequence[int]) -> list[int]:
    bounds = [0] * len(starts)
    later = 0
    for index in range(len(starts) - 1, -1, -1):
        bounds[index] = later
        if starts[index] > 0:
            later = starts[index]
    ends: list[int] = []
    prefix = 0
    for start, bound in zip(starts, bounds, strict=True):
        if start > 0:
            if bound == 0:
                stop = len(own)
            elif bound > start:
                stop = bisect_left(own, bound)
            else:
                stop = bisect_right(own, start)
            last = own[stop - 1] if stop > 0 else start
            prefix = max(prefix, start, last)
        ends.append(prefix)
    assert all(left <= right for left, right in pairwise(ends))
    return ends


def _causal_plan(row: Row, mask_field: str) -> tuple[int, list[int], list[int], Sequence[int]]:
    mask = _sequence(row, mask_field)
    messages = _sequence(row, "messages")
    if len(mask) > MAX_TURNS or len(mask) != len(messages):
        _reject("mask_message_length_mismatch")
    if any(type(flag) not in (int, bool) or flag not in (0, 1) for flag in mask):
        _reject("mask_not_binary")
    trainable = row.get("trainable")
    if type(trainable) is not bool:
        _reject("trainable_not_bool")
    turns = [index for index, flag in enumerate(mask) if flag] if trainable else []
    own = _own_seqs(row)
    starts: list[int] = []
    for turn in turns:
        message = messages[turn]
        if not isinstance(message, Mapping):
            _reject("message_not_object")
        starts.append(_seq(message.get("world_seq", 0), "world_seq"))
    return len(mask), turns, _end_seqs(starts, own), own


def _step_scores(ends: list[int], own: Sequence[int], peers: Sequence[int]) -> list[float]:
    scores: list[float] = []
    previous = 0
    for end in ends:
        own_count = bisect_right(own, end) - bisect_right(own, previous)
        peer_count = bisect_right(peers, end) - bisect_right(peers, previous)
        assert own_count >= 0 and peer_count >= 0
        scores.append((1 + own_count) / (1 + own_count + peer_count))
        previous = end
    return scores


def _conserved_weights(scores: list[float]) -> list[float]:
    count = len(scores)
    if count == 0:
        return []
    weights: list[float] = []
    remaining = _EXACT_UNIT
    observed = _NEUTRAL_SCORE
    for index in range(count - 1):
        score = scores[index]
        assert 0.0 < score <= 1.0
        observed += score
        future = (count - index - 1) * observed / (index + 2)
        weight = (remaining / _EXACT_UNIT) * (score / (score + future))
        numerator, denominator = weight.as_integer_ratio()
        spent = numerator * (_EXACT_UNIT // denominator)
        assert 0 < spent < remaining
        weights.append(weight)
        remaining -= spent
    weights.append(remaining / _EXACT_UNIT)
    assert 0.0 < weights[-1] <= 1.0 and math.fsum(weights) == 1.0
    return weights


def _step_credit(row: Row, peers: Sequence[int], mask_field: str) -> dict[str, Any]:
    length, turns, ends, own = _causal_plan(row, mask_field)
    active = _conserved_weights(_step_scores(ends, own, peers))
    weights = [0.0] * length
    for turn, weight in zip(turns, active, strict=True):
        weights[turn] = weight
    rl_weight = math.fsum(weights)
    assert rl_weight == (1.0 if turns else 0.0)
    return {"step_weights": weights, "active_turns": turns, "step_end_seqs": ends,
            "causal_prefix_seq": ends[-1] if ends else 0, "rl_weight": rl_weight}


def causal_step_weights(row: Row, world_events: Sequence[Row] = (), *,
                        mask_field: str = "loss_mask") -> dict[str, Any]:
    return _step_credit(row, peer_event_seqs(world_events, _own_actors(row)), mask_field)


def _unit_peers(unit: Row, world_events: Mapping[str, Sequence[Row]] | None,
                cache: PeerCache) -> Sequence[int]:
    episode = unit.get("episode_id")
    if world_events is None or not isinstance(episode, str) or episode not in world_events:
        return ()
    key = (episode, _own_actors(unit))
    if key not in cache:
        cache[key] = peer_event_seqs(world_events[episode], key[1])
    return cache[key]


def _unit_counterfactual(unit: Row, reward: float,
                         counterfactuals: Mapping[str, Row] | None) -> dict[str, float | None]:
    uid = unit.get("traj_uid")
    if counterfactuals is None or not isinstance(uid, str) or uid not in counterfactuals:
        return {"counterfactual_credit": None, "team_uplift": None}
    pair = counterfactuals[uid]
    if not isinstance(pair, Mapping) or "ablated_reward" not in pair:
        _reject("counterfactual_pair_invalid")
    return counterfactual_credit(reward, pair["ablated_reward"], pair.get("solo_reward"))


def _attachment(stat: dict[str, Any], credit: dict[str, Any], paired: dict[str, float | None],
                mode: str) -> dict[str, Any]:
    diagnostics = FrozenRow({
        "grouping_mode": mode, "group_mean": stat["group_mean"], "group_std": stat["group_std"],
        "group_size": stat["group_size"], "counterfactual_credit": paired["counterfactual_credit"],
        "team_uplift": paired["team_uplift"], "causal_prefix_seq": credit["causal_prefix_seq"],
        "step_weights": tuple(credit["step_weights"]),
    })
    return {"advantage": stat["advantage"], "rl_weight": credit["rl_weight"],
            "credit_diagnostics": diagnostics}


def _units(rows: Sequence[Row], max_rows: int) -> list[Row]:
    if not isinstance(rows, (list, tuple)):
        _reject("rows_not_sequence")
    units: list[Row] = []
    for row in rows:
        if not isinstance(row, Mapping):
            _reject("row_not_object")
        units.append(row)
        units.extend(_trajectories(row))
        if len(units) > max_rows:
            _reject("row_cap_exceeded")
    return units


def _assemble(rows: Sequence[Row], attached: list[dict[str, Any]]) -> list[FrozenRow]:
    enriched: list[FrozenRow] = []
    cursor = 0
    for row in rows:
        own = attached[cursor]
        nested = _trajectories(row)
        cursor += 1
        if nested:
            frozen = tuple(FrozenRow({**trajectory, **attached[cursor + offset]})
                           for offset, trajectory in enumerate(nested))
            cursor += len(nested)
            enriched.append(FrozenRow({**row, "trajectories": frozen, **own}))
        else:
            enriched.append(FrozenRow({**row, **own}))
    assert cursor == len(attached) and len(enriched) == len(rows)
    return enriched


def enrich_trainer_rows(rows: Sequence[Row], *, target: str = "superset", mode: str | None = None,
                        counterfactuals: Mapping[str, Row] | None = None,
                        world_events: Mapping[str, Sequence[Row]] | None = None,
                        max_rows: int = MAX_ROWS,
                        max_group_rows: int = MAX_GROUP_ROWS) -> list[FrozenRow]:
    if target not in SUPPORTED_TRAINERS:
        _reject("unsupported_trainer")
    grouping = mode if mode is not None else "c3" if target == "c3" else "grpo"
    units = _units(rows, max_rows)
    stats = group_advantages(units, mode=grouping, reward_field=_REWARD_FIELD[target],
                             max_rows=max_rows, max_group_rows=max_group_rows)
    cache: PeerCache = {}
    attached: list[dict[str, Any]] = []
    for unit, stat in zip(units, stats, strict=True):
        credit = _step_credit(unit, _unit_peers(unit, world_events, cache), _MASK_FIELD[target])
        paired = _unit_counterfactual(unit, stat["reward"], counterfactuals)
        attached.append(_attachment(stat, credit, paired, grouping))
    return _assemble(rows, attached)


def canonical_jsonl(rows: Sequence[Row]) -> bytes:
    assert len(rows) <= MAX_ROWS
    return b"".join(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                               allow_nan=False).encode("ascii") + b"\n" for row in rows)


def canonical_sha256(rows: Sequence[Row]) -> str:
    return hashlib.sha256(canonical_jsonl(rows)).hexdigest()
