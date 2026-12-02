#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any, TypedDict

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from tools._diff_sim_adversarial import check_adversarial_parity  # noqa: E402
from tools._diff_sim_check import SeedRun, Violation, evaluate_bespoke, evaluate_olam  # noqa: E402
from tools._diff_sim_check_ww import check_symlink_and_traversal  # noqa: E402
from tools._diff_sim_gen_bespoke import build_bespoke_trial  # noqa: E402
from tools._diff_sim_gen_olam import build_olam_trial  # noqa: E402
from tools._diff_sim_stress import check_stress_parity  # noqa: E402

FIXED_SEEDS = range(128)
MAX_SEED = 2**64 - 1
MAX_REGRESSIONS = 1024
MAX_HUNT_SEEDS = 2_000_000
DEFAULT_HUNT_SEED = 20261124
REGRESSIONS_PATH = Path(__file__).with_name("diff_sim_regressions.json")


class RegressionEntry(TypedDict):
    seed: int
    step: str
    invariant: str
    detail: str
    known: bool


def _parse_seed(raw: str) -> int:
    val = int(raw)
    if not 0 <= val <= MAX_SEED:
        raise argparse.ArgumentTypeError("seed must be an unsigned 64-bit integer")
    return val


def _parse_seconds(raw: str) -> int:
    val = int(raw)
    if not 1 <= val <= 86_400:
        raise argparse.ArgumentTypeError("seconds must be between 1 and 86400")
    return val


def _load_regressions(path: Path = REGRESSIONS_PATH) -> list[RegressionEntry]:
    assert path.is_file(), f"missing regressions file: {path}"
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw, list) and len(raw) <= MAX_REGRESSIONS
    entries: list[RegressionEntry] = []
    for item in raw:
        assert isinstance(item, dict)
        seed, step, inv = item.get("seed"), item.get("step"), item.get("invariant")
        det, known = item.get("detail", ""), item.get("known")
        assert type(seed) is int and 0 <= seed <= MAX_SEED
        assert isinstance(step, str) and bool(step)
        assert isinstance(inv, str) and bool(inv)
        assert isinstance(det, str) and type(known) is bool
        entries.append({"seed": seed, "step": step, "invariant": inv, "detail": det, "known": known})
    return entries


def _save_regressions(entries: list[RegressionEntry], path: Path = REGRESSIONS_PATH) -> None:
    assert len(entries) <= MAX_REGRESSIONS
    with TemporaryDirectory(prefix=".diff-sim-reg-", dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        staged.write_text(json.dumps(entries, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        staged.replace(path)


def _matches_entry(v: Violation, entry: RegressionEntry) -> bool:
    return (v.seed, v.step, v.invariant) == (entry["seed"], entry["step"], entry["invariant"])


def _execute_single_pass(seed: int) -> tuple[SeedRun, str]:
    assert 0 <= seed <= MAX_SEED
    rng = Random(seed)
    run = SeedRun(seed=seed)
    with TemporaryDirectory(prefix="diff-sim-") as tmp:
        root = Path(tmp)
        olam_spec = build_olam_trial(root, seed, rng)
        bespoke_spec = build_bespoke_trial(root, seed, rng)
        olam_sum = evaluate_olam(run, olam_spec)
        bespoke_sum = evaluate_bespoke(run, bespoke_spec)
        sec_sum = check_symlink_and_traversal(run, root, seed, rng)
        adv_sum = check_adversarial_parity(run, root, seed, rng)
        stress_sum = check_stress_parity(run, root, seed, rng)
    summary_payload: dict[str, Any] = {
        "seed": seed,
        "olam": olam_sum,
        "bespoke": bespoke_sum,
        "sec": sec_sum,
        "adv": adv_sum,
        "stress": stress_sum,
        "violations": [(v.step, v.invariant) for v in run.violations],
    }
    canon = json.dumps(
        summary_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    digest = hashlib.sha256(canon.encode("ascii")).hexdigest()
    assert len(digest) == 64
    return run, digest


def run_seed(seed: int) -> tuple[SeedRun, str]:
    run_a, sha_a = _execute_single_pass(seed)
    run_b, sha_b = _execute_single_pass(seed)
    run_a.trials += run_b.trials
    run_a.checks += run_b.checks
    v_sig_a = [(v.step, v.invariant) for v in run_a.violations]
    v_sig_b = [(v.step, v.invariant) for v in run_b.violations]
    run_a.require(
        "determinism",
        "byte-identical-seed-sha256",
        sha_a == sha_b and v_sig_a == v_sig_b,
        f"{sha_a} != {sha_b}",
    )
    return run_a, sha_a


def _run_check() -> int:
    started = time.monotonic()
    entries = _load_regressions()
    seeds = list(dict.fromkeys([*(e["seed"] for e in entries), *FIXED_SEEDS]))
    assert 1 <= len(seeds) <= MAX_REGRESSIONS + len(FIXED_SEEDS)
    tot_trials = tot_checks = unexpected = known = 0
    suite_hasher = hashlib.sha256()
    for seed in seeds:
        res, sha = run_seed(seed)
        suite_hasher.update(f"{seed}:{sha}\n".encode("ascii"))
        tot_trials += res.trials
        tot_checks += res.checks
        for v in res.violations:
            if any(e["known"] and _matches_entry(v, e) for e in entries):
                known += 1
                print(f"Known regression: {v.format_line()}")
            else:
                unexpected += 1
                print(f"Failure: {v.format_line()}", file=sys.stderr)
    elapsed = time.monotonic() - started
    suite_sha = suite_hasher.hexdigest()
    print(
        f"Seeds: {len(seeds)} (2 passes each). Trials: {tot_trials}. Invariants checked: {tot_checks}. "
        f"Unexpected: {unexpected}. Known: {known}. Suite SHA-256: {suite_sha}. Time: {elapsed:.2f} s."
    )
    return 1 if unexpected > 0 else 0


def _run_hunt(seconds: int, start_seed: int) -> int:
    started = time.monotonic()
    entries = _load_regressions()
    chooser = Random(start_seed)
    seed = start_seed
    explored = tot_trials = tot_checks = 0
    for step_idx in range(1, MAX_HUNT_SEEDS + 1):
        explored = step_idx
        res, _ = run_seed(seed)
        tot_trials += res.trials
        tot_checks += res.checks
        fresh = [v for v in res.violations if not any(_matches_entry(v, e) for e in entries)]
        if fresh:
            keep = fresh[: max(0, MAX_REGRESSIONS - len(entries))]
            for v in keep:
                entries.append({
                    "seed": v.seed,
                    "step": v.step,
                    "invariant": v.invariant,
                    "detail": v.detail,
                    "known": False,
                })
            _save_regressions(entries)
            for v in fresh[:20]:
                print(f"Failure: {v.format_line()}", file=sys.stderr)
            elapsed = time.monotonic() - started
            print(
                f"Explored: {explored}. Trials: {tot_trials}. Invariants checked: {tot_checks}. "
                f"Recorded: {len(keep)}. Start seed: {start_seed}. Time: {elapsed:.2f} s."
            )
            return 1
        if time.monotonic() - started >= seconds:
            break
        seed = chooser.getrandbits(64)
    elapsed = time.monotonic() - started
    print(
        f"Explored: {explored} seeds (2 passes each). Trials: {tot_trials}. "
        f"Invariants checked: {tot_checks}. No new violations. "
        f"Start seed: {start_seed}. Time: {elapsed:.2f} s."
    )
    return 0


def _run_replay(seed: int) -> int:
    res, sha = run_seed(seed)
    for v in res.violations:
        print(f"Failure: {v.format_line()}", file=sys.stderr)
    print(
        f"Seed: {seed}. Trials: {res.trials}. Invariants checked: {res.checks}. "
        f"Violations: {len(res.violations)}. Summary SHA-256: {sha}."
    )
    return 1 if res.violations else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tools/diff_sim.py")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    hunt_p = sub.add_parser("hunt")
    hunt_p.add_argument("--seconds", type=_parse_seconds, required=True)
    hunt_p.add_argument("--start-seed", type=_parse_seed, default=DEFAULT_HUNT_SEED)
    rep_p = sub.add_parser("replay")
    rep_p.add_argument("seed", type=_parse_seed)
    ns = parser.parse_args(argv)
    if ns.command == "check":
        return _run_check()
    if ns.command == "hunt":
        return _run_hunt(ns.seconds, ns.start_seed)
    assert ns.command == "replay"
    return _run_replay(ns.seed)


if __name__ == "__main__":
    raise SystemExit(main())
