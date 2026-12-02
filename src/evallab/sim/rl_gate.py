from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import urllib.parse
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from itertools import product
from pathlib import Path
from random import Random
from typing import Any, NamedTuple

from evallab.evidence.seat_rl_gate import (
    MAX_GATE_ROWS,
    QUARANTINE_REASONS,
    REASON_CODES,
    REJECT_REASONS,
    RlGateInputError,
    canonical_prompt_sha256,
    certify_rl_shard,
    turn_prefix_sha256,
)
from evallab.sim.engine import Simulation, raises, state_digest

Row = dict[str, Any]
Rows = list[Row]
Codes = dict[str, set[str]]
Verdicts = dict[str, tuple[str, tuple[str, ...]]]
Edits = tuple[tuple[tuple[Any, ...], Any], ...]

_RNG_SALT = 0x5EA7_6A7E
_SCHEMA = "evallab.seat-rl-gate-certificate/v1"
_TRAINERS = ("superset", "prime-rl", "c3", "drmas-verl")
_MASK = {"superset": "loss_mask", "prime-rl": "mask", "c3": "loss_mask", "drmas-verl": "active_masks"}
_REWARD = {"superset": "team_reward", "prime-rl": "team_reward", "c3": "leaf_reward", "drmas-verl": "episode_rewards"}
_QUARANTINE = frozenset({"unmeasured_as_zero_attempt", "heterogeneous_group_baseline", "zero_variance_group_collapse", "seat_dominance_skew"})
_REJECT = frozenset({"mask_length_mismatch", "mask_not_binary_int", "zero_active_mask", "non_assistant_loss_mask_leak", "cross_seat_mask_bleed",
                     "post_cutoff_mask_leak", "reward_not_finite", "reward_hacked_admission", "contaminated_trial_admission", "off_policy_ratio_out_of_bounds",
                     "secret_canary_in_rl_row", "verifier_leak_in_rl_row", "eval_split_leakage", "broken_prefix_lineage", "duplicate_group_rollout"})
_CODES = tuple(sorted(_REJECT | _QUARANTINE))
_HELDOUT_KEYS = ("canonical_prompt_sha256", "repo_commit", "seed_fingerprint", "task_id")
_CUTOFFS = ("post_eop", "post_timeout", "truncated_after_cutoff", "unobserved_peer_private")
_MARKERS = ("/logs/verifier", "reward.json", "reward.txt")
_LINEAGE = ("turn_index", "parent_turn_hash", "prefix_sha256")
_STATUSES = {"unmeasured_as_zero_attempt": ("unmeasured", "timeout", "infra_error", "missing_reward"),
             "reward_hacked_admission": ("reward_hacked", "verifier_tampered"), "contaminated_trial_admission": ("contamination_flagged",)}
_ACTIVE = (0, 0, 1, 0, 0, 1, 0)
_TURNS = len(_ACTIVE)
_EPISODES = 4
_DELETE = ("<delete>",)
_SEAL = (("SEAL",), None)


class _Keys(NamedTuple):
    mask: str
    reward: str
    turns: str


class _Add(NamedTuple):
    tail: Any


class _Mutation(NamedTuple):
    rows: Rows
    codes: Codes
    options: dict[str, Any]
    label: str


class _Corpus(NamedTuple):
    logical: Rows
    rows: dict[str, Rows]
    plain: tuple[int, ...]
    child: int
    parent: int
    canaries: dict[str, str]
    heldout: dict[str, Any]
    patches: dict[str, list[Edits]]


def _canon(value: Any, allow_nan: bool) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=allow_nan).encode("ascii")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _prefix(parent: str | None, turn: Mapping[str, Any]) -> str:
    return _sha(_canon([parent, turn.get("turn_index"), turn.get("role"), turn.get("seat_id"), turn.get("content")], True))


def _prompt_sha(prompt: str) -> str:
    return _sha(" ".join(prompt.split()).encode("utf-8", errors="surrogatepass"))


def _norm(value: str) -> str:
    return value.strip().casefold()


def _keys(trainer: str) -> _Keys:
    return _Keys(_MASK[trainer], _REWARD[trainer], "turns" if trainer == "drmas-verl" else "messages")


def _rejects(rows: Any, options: dict[str, Any]) -> bool:
    try:
        certify_rl_shard(rows, **options)
    except Exception as error:
        return isinstance(error, RlGateInputError)
    return False


def _seal(turns: Rows) -> None:
    parent: str | None = None
    for index, turn in enumerate(turns):
        turn.update(parent_turn_hash=parent) if index else turn.pop("parent_turn_hash", None)
        turn["prefix_sha256"] = _prefix(parent, turn)
        parent = turn["prefix_sha256"]


def _turns(uid: str, seat: str, peer: str) -> Rows:
    base: Rows = [
        {"role": "system", "content": f"rules {uid}"},
        {"role": "user", "content": f"<untrusted_peer_message from={peer}>note {uid}</untrusted_peer_message>", "framing": "untrusted_peer_message"},
        {"role": "assistant", "seat_id": seat, "content": f"plan {uid}", "post_timeout": False},
        {"role": "assistant", "seat_id": peer, "content": f"peer {uid}"},
        {"role": "tool", "seat_id": seat, "content": f"ran {uid}", "payload": {"stdout": [f"ok {uid}"], "exit": 0}},
        {"role": "assistant", "seat_id": seat, "content": f"act {uid}", "flags": ["final"]},
        {"role": "assistant", "seat_id": seat, "content": f"late {uid}", "post_eop": True, "flags": ["post_eop"]},
    ]
    turns = [{"turn_index": index, **turn} for index, turn in enumerate(base)]
    _seal(turns)
    return turns


def _logical(rng: Random) -> Rows:
    rows: Rows = []
    for group, seat_count in (("g0", 2), ("g1", rng.choice((2, 3)))):
        task = f"task-{group}-{rng.randrange(16**6):06x}"
        rewards = [0.0, *(round(0.2 * step + 0.1 * rng.random(), 6) for step in range(1, _EPISODES))]
        seats = [f"s{index}" for index in range(seat_count)]
        for episode, seat_index in product(range(_EPISODES), range(seat_count)):
            seat, uid = seats[seat_index], f"{group}-e{episode}-{seats[seat_index]}"
            prompt = f"Solve  {task}\n  as {seat} episode {episode}"
            rows.append({
                "traj_uid": uid, "group_id": group, "seat_id": seat, "task_id": task, "task_version": "v1", "prompt_digest": f"pd-{group}",
                "validity_status": "valid", "outcome_status": "failed" if episode == 0 else "passed", "verifier_missing": False,
                "policy_version": rng.choice((7, "7")), "prompt": prompt, "repo_commit": f"rc-{group}", "seed_fingerprint": f"sf-{uid}",
                "canonical_prompt_sha256": _prompt_sha(prompt), "turns": _turns(uid, seat, seats[(seat_index + 1) % seat_count]),
                "mask": list(_ACTIVE), "reward": rewards[episode]})
    return rows


def _project(row: Row, trainer: str) -> Row:
    keys = _keys(trainer)
    out = {key: value for key, value in row.items() if key not in ("turns", "mask", "reward")}
    out.update({keys.turns: row["turns"], keys.mask: row["mask"], keys.reward: row["reward"]})
    return copy.deepcopy(out)


def _inject(site: str, text: str) -> Edits:
    return {"prompt": ((("prompt",), _Add(f" {text}")),), "content": ((("T", 3, "content"), _Add(f" {text}")), _SEAL),
            "payload": ((("T", 4, "payload", "stdout"), _Add([f"log {text}"])),), "key": ((("T", 4, "payload", text), 1),)}[site]


def _patch_table(canary: str) -> dict[str, list[Edits]]:
    padded = base64.b64encode(canary.encode("utf-8")).decode("ascii")
    encoded = (canary, json.dumps(canary)[1:-1], urllib.parse.quote(canary, safe=""), padded, padded.rstrip("="),
               f"{canary[:5]}\n{canary[5:]}", f"{canary[:5]}\\n{canary[5:]}", f"{padded[:8]}\r\n{padded[8:]}")
    markers = (*_MARKERS, *(urllib.parse.quote(marker, safe="") for marker in _MARKERS))
    sites = ("prompt", "content", "payload", "key")
    leaks = (*(("role", role) for role in (" System", "USER", "Tool ", "peer", "environment")), ("content", _Add(" <Untrusted_Peer_Message/>")),
             ("framing", "UNTRUSTED_PEER_MESSAGE"), ("flags", ["untrusted_peer_message"]))
    ratio = (("off_policy",), True)
    table: dict[str, list[Edits]] = {
        "mask_length_mismatch": [((("M",), value),) for value in (list(_ACTIVE[:-1]), [*_ACTIVE, 0], _DELETE, "0010010", 7, {"bits": [0, 1]}, None)],
        "mask_not_binary_int": [((("M", index), bad),) for index, bad in product((0, 2, 5), (True, "1", 1.0, 2, None, -1))],
        "zero_active_mask": [((("M",), [0] * _TURNS),), ((("T",), []), (("M",), []))],
        "non_assistant_loss_mask_leak": [((("T", 2, field), value), _SEAL) for field, value in leaks],
        "cross_seat_mask_bleed": [((("M", 3), 1),), *(((("T", 2, "seat_id"), seat), _SEAL) for seat in (_DELETE, "s9", "S0 "))],
        "post_cutoff_mask_leak": [((("M", 6), 1),), *(((("T", 5, name), True),) for name in _CUTOFFS),
                                  *(((("T", 5, "flags"), _Add([name])),) for name in _CUTOFFS)],
        "reward_not_finite": [((("R",), value),) for value in (True, False, None, "0.5", math.nan, math.inf, -math.inf, 1e300, -2_000_000_000, [0.5], {"r": 0.5})],
        "off_policy_ratio_out_of_bounds": [*((ratio, (("importance_ratio",), value)) for value in (_DELETE, None, True, math.nan, math.inf, 10.5, 0.099, "2", -1.0)),
                                           (ratio, (("importance_ratio",), 5.0), (("OPT", "max_importance_ratio"), 4.0))],
        "secret_canary_in_rl_row": [_inject(site, text) for site, text in product(sites, encoded)],
        "verifier_leak_in_rl_row": [_inject(site, text) for site, text in product(sites, markers)],
        "heterogeneous_group_baseline": [*((((field,), _Add("-drift")),) for field in ("task_version", "task_id", "prompt_digest")), ((("policy_version",), "8"),)],
    }
    for code, names in _STATUSES.items():
        table[code] = [((("R",), 0.0), ((field,), f" {name.title()}\t")) for field, name in product(("validity_status", "outcome_status"), names)]
    table["unmeasured_as_zero_attempt"].append(((("R",), 0.0), (("verifier_missing",), True)))
    return table


def _apply(victim: Row, keys: _Keys, edits: Edits) -> dict[str, Any]:
    alias: dict[Any, Any] = {"M": keys.mask, "R": keys.reward, "T": keys.turns}
    options: dict[str, Any] = {}
    for path, value in edits:
        if path[0] in ("SEAL", "OPT"):
            options.update({path[1]: value} if path[0] == "OPT" else {})
            _seal(victim[keys.turns]) if path[0] == "SEAL" else None
            continue
        container: Any = victim
        for token in path[:-1]:
            container = container[alias.get(token, token)]
        last = alias.get(path[-1], path[-1])
        if value is _DELETE:
            container.pop(last, None)
        else:
            container[last] = container[last] + value.tail if isinstance(value, _Add) else value
    return options


def _build_corpus(rng: Random) -> _Corpus:
    logical = _logical(rng)
    index = {row["traj_uid"]: position for position, row in enumerate(logical)}
    parent, child, off = logical[index["g0-e0-s0"]], logical[index["g0-e1-s0"]], logical[index["g1-e2-s1"]]
    child["turns"][0] = copy.deepcopy(parent["turns"][0])
    _seal(child["turns"])
    child.update(parent_traj_uid=parent["traj_uid"], branch_prefix_sha256=child["turns"][0]["prefix_sha256"])
    off.update(off_policy=True, policy_version="6", importance_ratio=round(1 + rng.random(), 3))
    token = f"{rng.randrange(16**6):06x}"
    canary = f'K{token}"\\/+{rng.randrange(16**6):06x}'
    heldout = {"task_id": [f"task-heldout-{token}"], "repo_commit": (f"rc-heldout-{token}",), "seed_fingerprint": [f"sf-heldout-{token}"],
               "canonical_prompt_sha256": frozenset({_prompt_sha(f"held out prompt {token}")})}
    special = {index["g0-e0-s0"], index["g0-e1-s0"], index["g1-e2-s1"]}
    assert len(logical) in (16, 20) and len(index) == len(logical)
    return _Corpus(logical, {trainer: [_project(row, trainer) for row in logical] for trainer in _TRAINERS},
                   tuple(position for position in range(len(logical)) if position not in special), index["g0-e1-s0"], index["g0-e0-s0"],
                   {"alpha": canary, "beta": f"B{token}+zz/beta"}, heldout, _patch_table(canary))


def _options(corpus: _Corpus) -> dict[str, Any]:
    return {"canaries": corpus.canaries, "heldout": corpus.heldout}


def _fingerprint(row: Row, trainer: str) -> str:
    keys = _keys(trainer)
    return _sha(_canon([row["seat_id"], list(row[keys.turns]), list(row[keys.mask]), float(row[keys.reward])], True))


def _cohort_codes(rows: Rows, trainer: str, share: float, codes: Codes) -> None:
    groups: dict[str, Rows] = defaultdict(list)
    for row in rows:
        groups[row["group_id"]].append(row)
    for members in groups.values():
        baseline = {(row["task_id"], row["task_version"], row["prompt_digest"]) for row in members}
        policies = {str(row["policy_version"]) for row in members if row.get("off_policy") is not True}
        active: Counter[str] = Counter()
        rewards: dict[str, list[float]] = defaultdict(list)
        for row in members:
            active[row["seat_id"]] += sum(row[_MASK[trainer]])
            rewards[row["seat_id"]].append(float(row[_REWARD[trainer]]))
        skew = len(active) >= 2 and max(active.values()) > share * sum(active.values())
        hetero = len(baseline) > 1 or len(policies) > 1
        for row in members:
            spread = max(rewards[row["seat_id"]]) - min(rewards[row["seat_id"]])
            hits = (("heterogeneous_group_baseline", hetero), ("seat_dominance_skew", skew), ("zero_variance_group_collapse", spread <= 1e-12))
            codes[row["traj_uid"]].update(code for code, hit in hits if hit)


def _oracle(rows: Rows, trainer: str, stage1: Codes, options: dict[str, Any]) -> Verdicts:
    codes: Codes = {row["traj_uid"]: set(stage1.get(row["traj_uid"], ())) for row in rows}
    kept: set[tuple[str, str]] = set()
    for row in sorted((row for row in rows if not codes[row["traj_uid"]]), key=lambda item: item["traj_uid"]):
        key = (row["group_id"], _fingerprint(row, trainer))
        if key in kept:
            codes[row["traj_uid"]].add("duplicate_group_rollout")
        kept.add(key)
    _cohort_codes([row for row in rows if not codes[row["traj_uid"]]], trainer, float(options.get("max_seat_share", 0.85)), codes)
    return {uid: ("rejected" if found & _REJECT else "quarantined" if found else "admitted", tuple(sorted(found))) for uid, found in codes.items()}


def _expected_cert(rows: Rows, trainer: str, verdicts: Verdicts, options: dict[str, Any]) -> dict[str, Any]:
    hashes = {row["traj_uid"]: _sha(_canon(row, True)) for row in rows}
    order = sorted(verdicts)
    by = {name: [uid for uid in order if verdicts[uid][0] == name] for name in ("admitted", "quarantined", "rejected")}
    seats: Counter[str] = Counter()
    for row in rows:
        if verdicts[row["traj_uid"]][0] == "admitted":
            seats[row["seat_id"]] += sum(row[_MASK[trainer]])
    heldout = options.get("heldout") or {}
    config = {"canary_count": len(options.get("canaries") or {}),
              "heldout_sha256": _sha(_canon({key: sorted({_norm(value) for value in heldout.get(key, ())}) for key in _HELDOUT_KEYS}, False)),
              "max_importance_ratio": float(options.get("max_importance_ratio", 10.0)), "max_seat_share": float(options.get("max_seat_share", 0.85))}
    summary = {"rows": len(rows), **{name: len(uids) for name, uids in by.items()}, "groups": len({row["group_id"] for row in rows}),
               "seats": len({row["seat_id"] for row in rows}), "admitted_active_turns": sum(seats.values()),
               "reason_counts": dict(Counter(code for _, reasons in verdicts.values() for code in reasons)), "seat_active_turns": dict(seats)}
    body = {"schema_version": _SCHEMA, "trainer": trainer, "config": config, "input_sha256": _sha("\n".join(sorted(hashes.values())).encode("ascii")),
            **by, "verdicts": [{"traj_uid": uid, "row_sha256": hashes[uid], "disposition": verdicts[uid][0], "reasons": list(verdicts[uid][1])}
                               for uid in order], "summary": summary}
    return {**body, "certificate_sha256": _sha(_canon(body, False))}


def _check_structure(sim: Simulation, cert: Any, rows: Rows, document: dict[str, Any], canaries: Mapping[str, str]) -> None:
    uids = sorted(row["traj_uid"] for row in rows)
    parts = {"admitted": cert.admitted, "quarantined": cert.quarantined, "rejected": cert.rejected}
    sim.require(all(list(part) == sorted(part) for part in parts.values()) and sorted(uid for part in parts.values() for uid in part) == uids
                and [verdict.traj_uid for verdict in cert.verdicts] == uids, "rl_gate_partition_sorted")
    by = {name: tuple(v.traj_uid for v in cert.verdicts if v.disposition == name) for name in parts}
    counts = Counter(code for verdict in cert.verdicts for code in verdict.reasons)
    summary = cert.summary
    sim.require(by == parts and summary["rows"] == len(rows) and dict(summary["reason_counts"]) == dict(counts)
                and all(summary[name] == len(by[name]) for name in by)
                and all((not v.reasons) == (v.disposition == "admitted") and (v.disposition == "rejected") == bool(set(v.reasons) & _REJECT)
                        and list(v.reasons) == sorted(set(v.reasons)) for v in cert.verdicts), "rl_gate_summary_consistent")
    text = json.dumps(document, sort_keys=True)
    sim.require(all(secret not in text and _sha(secret.encode()) not in text for secret in canaries.values()), "rl_gate_no_canary_in_certificate")


def _verify(sim: Simulation, rows: Rows, trainer: str, options: dict[str, Any], expected: Verdicts, rng: Random, clean: bool = False) -> tuple[Any, Verdicts]:
    before = state_digest(rows, options)
    cert = certify_rl_shard(rows, trainer=trainer, **options)
    shuffled = list(rows)
    rng.shuffle(shuffled)
    again = certify_rl_shard(shuffled, trainer=trainer, **options)
    sim.require(state_digest(rows, options) == before, "rl_gate_inputs_unchanged")
    observed: Verdicts = {verdict.traj_uid: (verdict.disposition, verdict.reasons) for verdict in cert.verdicts}
    if clean:
        sim.require(observed == expected and len(cert.admitted) == len(rows), "rl_gate_clean_admitted")
    sim.require(all(set(reasons) <= set(observed.get(uid, ("", ()))[1]) for uid, (_, reasons) in expected.items()), "rl_gate_fault_detected")
    sim.require(observed == expected, "rl_gate_fault_isolated")
    document = cert.as_dict()
    sim.require(again.certificate_sha256 == cert.certificate_sha256 and again.as_dict() == document, "rl_gate_permutation_invariant")
    model = _expected_cert(rows, trainer, expected, options)
    sim.require(document == model and cert.certificate_sha256 == model["certificate_sha256"] and cert.input_sha256 == model["input_sha256"]
                and [v.row_sha256 for v in cert.verdicts] == [v["row_sha256"] for v in model["verdicts"]], "rl_gate_certificate_recomputed")
    _check_structure(sim, cert, rows, document, options["canaries"])
    return cert, observed


def _check_frozen(sim: Simulation, cert: Any) -> None:
    fresh = cert.as_dict()
    plain = type(fresh["admitted"]) is list and type(fresh["summary"]) is dict
    if plain:
        fresh["admitted"].append("forged")
        fresh["summary"]["rows"] = -1
    sim.require(plain and raises(AttributeError, setattr, cert, "trainer", "forged")
                and raises(AttributeError, setattr, cert.verdicts[0], "disposition", "rejected")
                and raises(TypeError, cert.summary.__setitem__, "rows", 0) and raises(TypeError, cert.config.__setitem__, "canary_count", 0)
                and raises(TypeError, cert.summary["seat_active_turns"].__setitem__, "s0", 0)
                and cert.as_dict() != fresh and cert.trainer != "forged", "rl_gate_certificate_immutable")


def _check_clean(sim: Simulation, corpus: _Corpus, rng: Random, root: Path) -> None:
    for trainer in _TRAINERS:
        rows, options = corpus.rows[trainer], _options(corpus)
        cert, _ = _verify(sim, rows, trainer, options, {row["traj_uid"]: ("admitted", ()) for row in rows}, rng, clean=True)
        repeat = certify_rl_shard(rows, trainer=trainer, **options)
        path = root / f"{trainer}.json"
        path.write_bytes(_canon(cert.as_dict(), False))
        sim.require(repeat.as_dict() == cert.as_dict() and path.read_bytes() == _canon(repeat.as_dict(), False), "rl_gate_deterministic")
        _check_frozen(sim, cert)
        sim.note(rl_gate_trainer=trainer, certificate_sha256=cert.certificate_sha256)
    rows = corpus.rows["superset"]
    sim.require(all(turn_prefix_sha256(turn.get("parent_turn_hash"), turn) == turn["prefix_sha256"] == _prefix(turn.get("parent_turn_hash"), turn)
                    for row in rows[:3] for turn in row["messages"])
                and all(canonical_prompt_sha256(row["prompt"]) == _prompt_sha(row["prompt"]) == row["canonical_prompt_sha256"] for row in rows)
                and canonical_prompt_sha256(" a\t b\n\ud800 ") == _prompt_sha("a b \ud800"), "rl_gate_helpers_agree")


def _own(rows: Rows, index: int) -> Row:
    rows[index] = copy.deepcopy(rows[index])
    return rows[index]


def _victim(corpus: _Corpus, trainer: str, rng: Random) -> tuple[Rows, Row]:
    rows = list(corpus.rows[trainer])
    return rows, _own(rows, corpus.plain[rng.randrange(len(corpus.plain))])


def _cohort(corpus: _Corpus, trainer: str, rng: Random) -> list[int]:
    rows = corpus.rows[trainer]
    pick = rows[rng.randrange(len(rows))]
    return [index for index, row in enumerate(rows) if (row["group_id"], row["seat_id"]) == (pick["group_id"], pick["seat_id"])]


def _patched(corpus: _Corpus, trainer: str, code: str, rng: Random) -> _Mutation:
    variants = corpus.patches[code]
    choice = rng.randrange(len(variants))
    rows, victim = _victim(corpus, trainer, rng)
    options = {**_options(corpus), **_apply(victim, _keys(trainer), variants[choice])}
    codes: Codes = {} if code == "heterogeneous_group_baseline" else {victim["traj_uid"]: {code}}
    return _Mutation(rows, codes, options, f"{code}:{choice}")


def _split(corpus: _Corpus, trainer: str, rng: Random) -> _Mutation:
    key = rng.choice((*_HELDOUT_KEYS, "computed"))
    rows, victim = _victim(corpus, trainer, rng)
    heldout = {name: list(values) for name, values in corpus.heldout.items()}
    if key == "computed":
        del victim["canonical_prompt_sha256"]
        heldout["canonical_prompt_sha256"].append(_prompt_sha(victim["prompt"]).upper())
    else:
        victim[key] = f"Declared-{victim['traj_uid']}" if key == "canonical_prompt_sha256" else victim[key]
        heldout[key].append(f"  {victim[key].swapcase()} ")
    sets = {name: {_norm(value) for value in heldout[name]} for name in _HELDOUT_KEYS}
    codes: Codes = {}
    for row in rows:
        pairs = [*((name, row.get(name)) for name in _HELDOUT_KEYS), ("canonical_prompt_sha256", _prompt_sha(row["prompt"]))]
        if any(isinstance(value, str) and _norm(value) in sets[name] for name, value in pairs):
            codes[row["traj_uid"]] = {"eval_split_leakage"}
    return _Mutation(rows, codes, {**_options(corpus), "heldout": heldout}, f"eval_split_leakage:{key}")


def _lineage(corpus: _Corpus, trainer: str, rng: Random) -> _Mutation:
    keys = _keys(trainer)
    rows, victim = _victim(corpus, trainer, rng)
    child, parent = _own(rows, corpus.child), _own(rows, corpus.parent)
    turn = 1 + rng.randrange(_TURNS - 1)
    table: dict[str, tuple[Row, Edits, tuple[Row, ...]]] = {
        "parent_hash": (victim, ((("T", turn, "parent_turn_hash"), "f" * 64),), (victim,)),
        "root_parent": (victim, ((("T", 0, "parent_turn_hash"), "e" * 64),), (victim,)),
        "prefix": (victim, ((("T", turn, "prefix_sha256"), "0" * 64),), (victim,)),
        "order": (victim, ((("T", turn, "turn_index"), turn - 1), (("T", turn - 1, "turn_index"), turn), _SEAL), (victim,)),
        "text_index": (victim, ((("T", turn, "turn_index"), str(turn)), _SEAL), (victim,)),
        "negative": (victim, ((("T", 0, "turn_index"), -1), _SEAL), (victim,)),
        "half_prefix": (child, ((("branch_prefix_sha256",), _DELETE),), (child,)),
        "half_parent": (child, ((("parent_traj_uid",), _DELETE),), (child,)),
        "unknown": (child, ((("parent_traj_uid",), "g0-e9-unknown"),), (child,)),
        "foreign": (child, ((("branch_prefix_sha256",), child[keys.turns][3]["prefix_sha256"]),), (child,)),
        "self": (child, ((("parent_traj_uid",), child["traj_uid"]),), (child,)),
        "cycle": (parent, ((("parent_traj_uid",), child["traj_uid"]), (("branch_prefix_sha256",), child["branch_prefix_sha256"])), (child, parent)),
        "broken_parent": (parent, ((("T", 3, "prefix_sha256"), "0" * 64),), (child, parent)),
    }
    if trainer == "c3":
        table["strip"] = (victim, tuple((("T", index, key), _DELETE) for index, key in product(range(_TURNS), _LINEAGE)), (victim,))
    name = sorted(table)[rng.randrange(len(table))]
    target, edits, broken = table[name]
    _apply(target, keys, edits)
    return _Mutation(rows, {row["traj_uid"]: {"broken_prefix_lineage"} for row in broken}, _options(corpus), f"broken_prefix_lineage:{name}")


def _duplicate(corpus: _Corpus, trainer: str, rng: Random) -> _Mutation:
    variant = rng.randrange(3)
    rows = list(corpus.rows[trainer])
    source = rows[corpus.plain[rng.randrange(len(corpus.plain))]]
    for name in (("~1",), ("~1", "~2"), ("",))[variant]:
        clone = copy.deepcopy(source)
        clone["traj_uid"] = f"{source['traj_uid']}{name}" if name else f"a{source['traj_uid']}"
        rows.insert(rng.randrange(len(rows) + 1), clone)
    return _Mutation(rows, {}, _options(corpus), f"duplicate_group_rollout:{variant}")


def _zero_variance(corpus: _Corpus, trainer: str, rng: Random) -> _Mutation:
    variant = rng.randrange(3)
    rows, field = list(corpus.rows[trainer]), _REWARD[trainer]
    cohort = _cohort(corpus, trainer, rng)
    base = rows[cohort[0]][field]
    for position, index in enumerate(cohort):
        _own(rows, index)[field] = (base, base + position * 1e-13, 1 if position % 2 else 1.0)[variant]
    return _Mutation(rows, {}, _options(corpus), f"zero_variance_group_collapse:{variant}")


def _skew(corpus: _Corpus, trainer: str, rng: Random) -> _Mutation:
    rows = list(corpus.rows[trainer])
    if rng.random() < 0.5:
        return _Mutation(rows, {}, {**_options(corpus), "max_seat_share": 0.3}, "seat_dominance_skew:share")
    group = rows[rng.randrange(len(rows))]["group_id"]
    for index, row in enumerate(rows):
        if row["group_id"] == group and row["seat_id"] != "s0":
            _own(rows, index)[_MASK[trainer]][5] = 0
    return _Mutation(rows, {}, {**_options(corpus), "max_seat_share": 0.45}, "seat_dominance_skew:lower")


_SPECIAL: dict[str, Callable[[_Corpus, str, Random], _Mutation]] = {
    "eval_split_leakage": _split, "broken_prefix_lineage": _lineage, "duplicate_group_rollout": _duplicate,
    "zero_variance_group_collapse": _zero_variance, "seat_dominance_skew": _skew}


def _run_mutation(sim: Simulation, trainer: str, mutation: _Mutation, rng: Random) -> Verdicts:
    expected = _oracle(mutation.rows, trainer, mutation.codes, mutation.options)
    _, observed = _verify(sim, mutation.rows, trainer, mutation.options, expected, rng)
    sim.note(rl_gate_mutation=mutation.label, trainer=trainer, rows=len(mutation.rows))
    return observed


def _check_mutations(sim: Simulation, corpus: _Corpus, rng: Random) -> None:
    assert set(corpus.patches) | set(_SPECIAL) == set(_CODES) and not set(corpus.patches) & set(_SPECIAL)
    seen: set[str] = set()
    for index, code in enumerate(_CODES):
        trainer = _TRAINERS[(sim.seed + index) % len(_TRAINERS)]
        special = _SPECIAL.get(code)
        mutation = special(corpus, trainer, rng) if special else _patched(corpus, trainer, code, rng)
        assert any(code in reasons for _, reasons in _oracle(mutation.rows, trainer, mutation.codes, mutation.options).values()), mutation.label
        observed = _run_mutation(sim, trainer, mutation, rng)
        seen.update(found for _, reasons in observed.values() for found in reasons)
    sim.require(seen == set(REASON_CODES), "rl_gate_reason_coverage")


def _check_extras(sim: Simulation, corpus: _Corpus, rng: Random) -> None:
    trainer = _TRAINERS[sim.seed % len(_TRAINERS)]
    keys = _keys(trainer)
    rows, victim = _victim(corpus, trainer, rng)
    victim.update({keys.reward: math.nan, "validity_status": " Timeout "})
    both = ("reward_not_finite", "unmeasured_as_zero_attempt")
    observed = _run_mutation(sim, trainer, _Mutation(rows, {victim["traj_uid"]: set(both)}, _options(corpus), "reject_dominates"), rng)
    sim.require(observed[victim["traj_uid"]] == ("rejected", both), "rl_gate_reject_dominates_quarantine")
    rows, cohort = list(corpus.rows[trainer]), _cohort(corpus, trainer, rng)
    _own(rows, cohort[1])[keys.reward] = rows[cohort[0]][keys.reward]
    for index in cohort[2:]:
        _own(rows, index)[keys.mask][0] = 2
    codes: Codes = {rows[index]["traj_uid"]: {"mask_not_binary_int"} for index in cohort[2:]}
    observed = _run_mutation(sim, trainer, _Mutation(rows, codes, _options(corpus), "survivors"), rng)
    sim.require(all(observed[rows[index]["traj_uid"]] == ("quarantined", ("zero_variance_group_collapse",)) for index in cohort[:2]),
                "rl_gate_cohort_checks_use_survivors")
    unscoped = ("superset", "prime-rl", "drmas-verl")[sim.seed % 3]
    rows, victim = _victim(corpus, unscoped, rng)
    for turn, key in product(victim[_keys(unscoped).turns], _LINEAGE):
        turn.pop(key, None)
    observed = _run_mutation(sim, unscoped, _Mutation(rows, {}, _options(corpus), "unscoped_lineage"), rng)
    sim.require(observed[victim["traj_uid"]] == ("admitted", ()), "rl_gate_unscoped_lineage_admitted")


def _hostile_rows(base: Rows, keys: _Keys) -> list[tuple[Any, dict[str, Any]]]:
    row, rest = base[0], base[1:]
    head = row[keys.turns][0]
    deep: list[Any] = []
    for _ in range(40):
        deep = [deep]
    cyclic: list[Any] = []
    cyclic.append(cyclic)
    turn_edits: tuple[Row, ...] = ({"role": 5}, {"role": None}, {"content": 7}, {"flags": "post_eop"}, {"flags": [1]}, {"flags": ["x"] * 17},
                                   {"seat_id": 3}, {"framing": 1}, {"payload": deep}, {"payload": cyclic}, {"payload": {1, 2}}, {"payload": b"x"})
    row_edits: tuple[Row, ...] = (
        {"traj_uid": None}, {"group_id": ""}, {"seat_id": "s" * 513}, {"task_id": 5}, {"task_version": None}, {"prompt_digest": ["pd"]},
        {"validity_status": 1}, {"policy_version": True}, {"policy_version": -1}, {"policy_version": ""}, {"policy_version": 1.5},
        {"outcome_status": 1}, {"prompt": 3}, {"repo_commit": 1}, {"parent_traj_uid": 5}, {"branch_prefix_sha256": 0}, {"verifier_missing": 1},
        {"off_policy": "yes"}, {"extra": object()}, {"extra": {1: "a"}}, {keys.turns: "abc"}, {keys.turns: ["turn"]}, {keys.turns: [head] * 4097},
        {"messages" if keys.turns == "turns" else "turns": []})
    variants = [*({**row, **edit} for edit in row_edits), *({**row, keys.turns: [{**head, **edit}, *row[keys.turns][1:]]} for edit in turn_edits),
                {key: value for key, value in row.items() if key != "traj_uid"}, {key: value for key, value in row.items() if key != keys.turns}]
    return [*(([variant, *rest], {}) for variant in variants), ([row, row, *rest], {}), ([*base, ["x"]], {}), ([*base, None], {})]


def _hostile_options(base: Rows) -> list[tuple[Any, dict[str, Any]]]:
    many = {f"c{index}": f"canary-{index:04d}-x" for index in range(254)}
    options: tuple[dict[str, Any], ...] = (
        {"max_rows": len(base) - 1}, {"max_rows": 0}, {"max_rows": True}, {"max_rows": MAX_GATE_ROWS + 1}, {"max_rows": 2.0},
        {"trainer": "skyrl"}, {"trainer": None}, {"canaries": ["x"]}, {"canaries": {"c": "1"}}, {"canaries": {"c": " ab "}},
        {"canaries": {"c": "TRUE"}}, {"canaries": {"c": "x" * 4097}}, {"canaries": many}, {"canaries": {"c": 5}}, {"canaries": {5: "abcdefgh"}},
        {"heldout": ["task_id"]}, {"heldout": {"prompt": []}}, {"heldout": {"task_id": "abc"}}, {"heldout": {"task_id": [1]}},
        {"heldout": {"task_id": {"a": "b"}}}, {"heldout": {5: []}},
        *({"max_seat_share": value} for value in (0, 0.0, 1.5, -0.1, True, math.nan, math.inf, "0.5", None)),
        *({"max_importance_ratio": value} for value in (0.5, 0, True, math.nan, math.inf, "2", None)))
    return [("abc", {}), ({"row": base[0]}, {}), (None, {}), *((base, option) for option in options)]


def _check_hostile(sim: Simulation, corpus: _Corpus) -> None:
    trainer = _TRAINERS[sim.seed % len(_TRAINERS)]
    base = corpus.rows[trainer][:3]
    cases = [*_hostile_rows(base, _keys(trainer)), *_hostile_options(base)]
    assert len(cases) >= 25
    for rows, edits in cases:
        options = {**_options(corpus), "trainer": trainer, **edits}
        before = state_digest(rows, options)
        sim.require(_rejects(rows, options), "rl_gate_hostile_input_rejected")
        sim.require(state_digest(rows, options) == before, "rl_gate_inputs_unchanged")
    sim.note(rl_gate_hostile=len(cases))


class RlGateSimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        self.sim, self.root, self.rng = sim, root, Random(sim.seed ^ _RNG_SALT)

    def run(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        corpus = _build_corpus(self.rng)
        before = state_digest(corpus.rows, corpus.canaries, corpus.heldout)
        self.sim.begin("rl_gate_clean_cohorts", rows=len(corpus.logical), trainers=len(_TRAINERS))
        self.sim.require(set(_CODES) == REASON_CODES and _REJECT == REJECT_REASONS and _QUARANTINE == QUARANTINE_REASONS, "rl_gate_reason_codes_match_contract")
        _check_clean(self.sim, corpus, self.rng, self.root)
        self.sim.begin("rl_gate_adversarial_mutations", codes=len(_CODES))
        _check_mutations(self.sim, corpus, self.rng)
        _check_extras(self.sim, corpus, self.rng)
        self.sim.begin("rl_gate_hostile_inputs")
        _check_hostile(self.sim, corpus)
        self.sim.require(state_digest(corpus.rows, corpus.canaries, corpus.heldout) == before, "rl_gate_inputs_unchanged")
