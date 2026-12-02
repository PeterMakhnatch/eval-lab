from __future__ import annotations

import hashlib
import json
import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import patch

from evallab.evidence import multiagent_adapter as ev_adapter
from evallab.evidence.multiagent_adapter import read_multiagent_trial
from evallab.evidence.world_events import load_world_events
from muster import load as muster_load
from muster.model import Problem as MusterProblem
from muster.model import SeatTrial
from tidegauge import load as tg_load
from tools._diff_sim_adversarial import _base_result, _write_base_trial
from tools._diff_sim_check import SeedRun
from tools._diff_sim_gen_olam import HMAC_KEY_VALID, dump_jsonl, seal_hash_chain, write_json
from worldwatch import _chain as ww_chain
from worldwatch import _io as ww_io
from worldwatch import _trial as ww_trial
from worldwatch import validity as ww_validity

MUTANT_EXPECTED = {
    "evallab_result_symlink": "evallab-result-symlink-refused",
    "tidegauge_result_symlink": "tidegauge-result-symlink-refused",
    "muster_result_symlink": "muster-result-symlink-refused",
    "worldwatch_parent_symlink": "worldwatch-parent-symlink-refused",
    "worldwatch_invalid_utf8": "worldwatch-non-utf8-rejected",
}
MUTANTS = tuple(MUTANT_EXPECTED)
PATH_NAMES = (
    "nested",
    "caf\u00e9",
    "cafe\u0301",
    "tab\tname",
    "line\nbreak",
    "ctrl\x01",
    "separator\u2028",
    "rtl\u202e",
)
RESULT_MUTANTS = frozenset({
    "evallab_result_symlink",
    "tidegauge_result_symlink",
    "muster_result_symlink",
})
MAX_TREE_ENTRIES = 512
MAX_TREE_DEPTH = 16


@dataclass(frozen=True)
class StressSpec:
    depth: int
    segments: tuple[str, ...]
    payloads: tuple[bytes, ...]
    mutant: str


def _make_spec(seed: int, rng: Random) -> StressSpec:
    depth = 4 + rng.randrange(5)
    segments = tuple(rng.choice(PATH_NAMES) for _ in range(depth))
    payloads = tuple(
        bytes((0, 255, 254, 1, 10, 13)) + rng.randbytes(24)
        for _ in range(depth)
    )
    mutant = MUTANTS[seed % len(MUTANTS)] if seed < 128 else rng.choice(MUTANTS)
    assert len(segments) == len(payloads) == depth
    return StressSpec(depth, segments, payloads, mutant)


def _event_bytes() -> bytes:
    rows = seal_hash_chain([
        {
            "seq": 1,
            "t": 1_770_900_001.0,
            "seat": "p1",
            "kind": "open",
            "method": "POST",
            "status": 200,
            "ok": True,
            "request": {"box": 1},
            "response": {"flag": True},
        },
        {
            "seq": 2,
            "t": 1_770_900_002.0,
            "seat": None,
            "kind": "admin.close",
            "method": "POST",
            "status": 200,
            "ok": True,
            "request": {},
            "response": {"closed": True},
        },
    ], HMAC_KEY_VALID)
    return dump_jsonl(rows)


def _write_clean_trial(trial_dir: Path, spec: StressSpec) -> None:
    _write_base_trial(trial_dir, model=True)
    events = trial_dir / "verifier" / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    events.write_bytes(_event_bytes())
    nested = trial_dir / "seats" / "p1" / "agent"
    for depth, (segment, payload) in enumerate(zip(spec.segments, spec.payloads, strict=True)):
        nested = nested / segment
        nested.mkdir()
        artifact = nested / f"payload-{depth}-{PATH_NAMES[depth]}.bin"
        artifact.write_bytes(payload)
        assert artifact.lstat().st_size == len(payload)
    assert len(spec.segments) <= MAX_TREE_DEPTH


def _tree_digest(root: Path) -> str:
    stack: list[tuple[Path, int]] = [(root, 0)]
    entries: list[dict[str, str]] = []
    while stack:
        assert len(entries) <= MAX_TREE_ENTRIES
        path, depth = stack.pop()
        assert depth <= MAX_TREE_DEPTH
        info = path.lstat()
        rel = "." if path == root else path.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            entries.append({"path": rel, "kind": "dir"})
            children = sorted(path.iterdir(), reverse=True)
            for child in children:
                stack.append((child, depth + 1))
            continue
        assert stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)
        entries.append({
            "path": rel,
            "kind": "file",
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        })
    assert 1 <= len(entries) <= MAX_TREE_ENTRIES + 1
    canon = json.dumps(entries, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("ascii")).hexdigest()


def _check_clean(run: SeedRun, trial_dir: Path) -> dict[str, Any]:
    ev = run.capture("stress/parity/evallab", lambda: read_multiagent_trial(trial_dir))
    ww = run.capture("stress/parity/worldwatch", lambda: ww_trial.load_trial_bundle(trial_dir, "olam"))
    tg = run.capture("stress/parity/tidegauge", lambda: tg_load.load_arm(trial_dir))
    mu = run.capture("stress/parity/muster", lambda: muster_load.load_trial(trial_dir))
    if ev is None or ww is None or tg is None or mu is None:
        return {"loaded": False}
    member = ev.members[0] if ev.members else None
    trial = tg.trials[0] if tg.trials else None
    seat = mu.seats[0] if isinstance(mu, SeatTrial) and mu.seats else None
    ww_seat = ww.seats[0] if ww.seats else None
    loaded = member is not None and trial is not None and seat is not None and ww_seat is not None
    run.require("stress/parity", "deep-binary-bundle-loaded-4way", loaded and ww.result_state == "ready")
    if member is None or trial is None or seat is None or ww_seat is None:
        return {"loaded": False}
    roster = (member.member_id, ww_seat.seat, trial.seat_runs[0].name, seat.seat)
    run.require("stress/parity", "unicode-control-paths-preserve-roster", roster == ("p1", "p1", "p1", "p1"), str(roster))
    usage = member.usage
    tokens = (
        usage.n_input_tokens, usage.n_cache_tokens, usage.n_output_tokens,
        trial.tokens_in, trial.tokens_cache, trial.tokens_out,
        seat.tokens_in, seat.tokens_cache, seat.tokens_out,
    )
    run.require("stress/parity", "binary-artifacts-preserve-token-parity", tokens == (10, 2, 5, 10, 2, 5, 10, 2, 5), str(tokens))
    mu_reward = mu.rewards.get("reward") if isinstance(mu, SeatTrial) else None
    rewards = ((ev.rewards or {}).get("reward"), ww.reward, trial.reward, mu_reward)
    costs = (usage.cost_usd, ww.cost_usd, trial.cost_usd, seat.cost_usd)
    run.require("stress/parity", "deep-tree-reward-cost-parity", rewards == (1.0, 1.0, 1.0, 1.0) and costs == (0.25, 0.25, 0.25, 0.25), f"rewards={rewards} costs={costs}")
    return {"loaded": True, "roster": roster, "rewards": rewards, "costs": costs}


def _check_result_attack(run: SeedRun, trial_dir: Path) -> dict[str, str]:
    ev = run.capture("stress/containment/evallab", lambda: read_multiagent_trial(trial_dir))
    ww = run.capture("stress/containment/worldwatch", lambda: ww_trial.load_trial_bundle(trial_dir, "olam"))
    tg = run.capture("stress/containment/tidegauge", lambda: tg_load.load_arm(trial_dir))
    mu = run.capture("stress/containment/muster", lambda: muster_load.load_trial(trial_dir))
    if ev is None or ww is None or tg is None or mu is None:
        return {"loaded": "false"}
    ev_safe = "result_json:missing" in ev.anomalies and ev.reward_valid is not True
    ww_safe = ww.result_state == "unreadable" and ww.reward is None
    tg_safe = not tg.trials
    mu_safe = isinstance(mu, MusterProblem)
    step = "stress/containment"
    run.require(step, "evallab-result-symlink-refused", ev_safe, str(ev.anomalies))
    run.require(step, "worldwatch-result-symlink-refused", ww_safe, ww.result_state)
    run.require(step, "tidegauge-result-symlink-refused", tg_safe, str(len(tg.trials)))
    run.require(step, "muster-result-symlink-refused", mu_safe, type(mu).__name__)
    return {"evallab": str(ev_safe), "worldwatch": str(ww_safe), "tidegauge": str(tg_safe), "muster": str(mu_safe)}


def _check_parent_attack(run: SeedRun, trial_dir: Path) -> dict[str, str]:
    path = trial_dir / "verifier" / "events.jsonl"
    static = run.capture("stress/containment/static", lambda: ww_chain.read_jsonl_static(path, require_seq=True, root=trial_dir))
    validity = run.capture("stress/containment/validity", lambda: ww_validity.classify_trial_validity(trial_dir, "olam"))
    wlog = run.capture("stress/containment/evallab", lambda: load_world_events(trial_dir))
    logs = run.capture("stress/containment/muster", lambda: muster_load.event_logs(trial_dir))
    if static is None or validity is None or wlog is None or logs is None:
        return {"loaded": "false"}
    ww_safe = static[1] is False and validity.get("reason") == "corrupt-world-log"
    ev_safe = not wlog.event_log_present and not wlog.events
    mu_safe = logs.get("graded") is None
    step = "stress/containment"
    run.require(step, "worldwatch-parent-symlink-refused", ww_safe, f"static={static[1]} validity={validity.get('reason')}")
    run.require(step, "evallab-parent-symlink-refused", ev_safe)
    run.require(step, "muster-parent-symlink-refused", mu_safe)
    return {"worldwatch": str(ww_safe), "evallab": str(ev_safe), "muster": str(mu_safe)}


def _check_utf8_attack(run: SeedRun, trial_dir: Path) -> dict[str, str]:
    path = trial_dir / "verifier" / "events.jsonl"
    static = run.capture("stress/containment/static", lambda: ww_chain.read_jsonl_static(path, root=trial_dir))
    validity = run.capture("stress/containment/validity", lambda: ww_validity.classify_trial_validity(trial_dir, "olam"))
    wlog = run.capture("stress/containment/evallab", lambda: load_world_events(trial_dir))
    if static is None or validity is None or wlog is None:
        return {"loaded": "false"}
    ww_safe = static[1] is False and validity.get("reason") == "corrupt-world-log"
    ev_safe = wlog.event_log_present and not wlog.parse_errors and len(wlog.events) == 1
    run.require("stress/containment", "worldwatch-non-utf8-rejected", ww_safe, f"static={static[1]} error={static[2]}")
    run.require("stress/containment", "evallab-non-utf8-tolerant-classification", ev_safe, str(wlog.parse_errors))
    return {"worldwatch": str(ww_safe), "evallab": str(ev_safe)}


def _write_attack(base: Path, mutant: str) -> Path:
    trial_dir = base / "attack" / "trial"
    outside = base / "attack" / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    _write_base_trial(trial_dir, model=True)
    if mutant in RESULT_MUTANTS:
        write_json(outside / "result.json", _base_result(True))
        (trial_dir / "result.json").unlink()
        os.symlink(outside / "result.json", trial_dir / "result.json")
    elif mutant == "worldwatch_parent_symlink":
        (outside / "events.jsonl").write_bytes(_event_bytes())
        os.symlink(outside, trial_dir / "verifier")
    else:
        assert mutant == "worldwatch_invalid_utf8"
        events = trial_dir / "verifier" / "events.jsonl"
        events.parent.mkdir(parents=True, exist_ok=True)
        events.write_bytes(b'{"seq":1,"t":1770900001.0,"seat":"p1","kind":"open","text":"\xff"}\n')
    return trial_dir


def _check_attack(run: SeedRun, trial_dir: Path, mutant: str) -> dict[str, str]:
    if mutant in RESULT_MUTANTS:
        return _check_result_attack(run, trial_dir)
    if mutant == "worldwatch_parent_symlink":
        return _check_parent_attack(run, trial_dir)
    assert mutant == "worldwatch_invalid_utf8"
    return _check_utf8_attack(run, trial_dir)


def _unsafe_regular_file(root: Path, *parts: str) -> Path:
    assert parts
    return root.joinpath(*parts)


def _unsafe_read_json(path: Path) -> tuple[Any, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError, RecursionError) as exc:
        return None, str(exc)


def _unsafe_read_text(path: Path, **kwargs: Any) -> tuple[str | None, str | None]:
    _ = kwargs
    try:
        return path.read_bytes().decode("utf-8", errors="replace"), None
    except OSError as exc:
        return None, str(exc)


def _install_mutant(stack: ExitStack, mutant: str) -> None:
    if mutant == "evallab_result_symlink":
        stack.enter_context(patch.object(ev_adapter, "safe_regular_file", _unsafe_regular_file))
    elif mutant == "tidegauge_result_symlink":
        stack.enter_context(patch.object(tg_load, "_rfile", _unsafe_regular_file))
    elif mutant == "muster_result_symlink":
        stack.enter_context(patch.object(muster_load, "read_json", _unsafe_read_json))
    elif mutant == "worldwatch_parent_symlink":
        stack.enter_context(patch.object(ww_chain, "check_no_symlink_ancestors", lambda *args, **kwargs: None))
        stack.enter_context(patch.object(ww_io, "check_no_symlink_ancestors", lambda *args, **kwargs: None))
    else:
        assert mutant == "worldwatch_invalid_utf8"
        stack.enter_context(patch.object(ww_chain, "read_regular_text", _unsafe_read_text))


def _run_mutant(run: SeedRun, trial_dir: Path, seed: int, mutant: str) -> list[list[str]]:
    mutant_run = SeedRun(seed=seed)
    with ExitStack() as stack:
        _install_mutant(stack, mutant)
        _check_attack(mutant_run, trial_dir, mutant)
    expected = MUTANT_EXPECTED[mutant]
    signatures = [[v.step, v.invariant] for v in mutant_run.violations]
    caught = ["stress/containment", expected] in signatures
    uncaught = any(v.invariant == "no-uncaught-exception" for v in mutant_run.violations)
    run.require("stress/mutants", f"{mutant}-caught", caught and not uncaught, str(signatures))
    return signatures


def check_stress_parity(run: SeedRun, root: Path, seed: int, rng: Random) -> dict[str, Any]:
    assert 0 <= seed <= 2**64 - 1
    spec = _make_spec(seed, rng)
    base = root / "stress"
    clean_a = base / "clean_a"
    clean_b = base / "clean_b"
    _write_clean_trial(clean_a, spec)
    _write_clean_trial(clean_b, spec)
    digest_a = _tree_digest(clean_a)
    digest_b = _tree_digest(clean_b)
    run.require("stress/replay", "deterministic-deep-tree-digest", digest_a == digest_b, f"{digest_a} != {digest_b}")
    run.trials += 2
    observed = _check_clean(run, clean_a)
    attack_dir = _write_attack(base, spec.mutant)
    attack = _check_attack(run, attack_dir, spec.mutant)
    mutant_violations = _run_mutant(run, attack_dir, seed, spec.mutant)
    return {
        "depth": spec.depth,
        "bundle_sha256": digest_a,
        "observed": observed,
        "attack": attack,
        "mutant": spec.mutant,
        "mutant_violations": mutant_violations,
    }
