from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import TypedDict

from campaign import (
    sim_admission,
    sim_alloc,
    sim_cost,
    sim_cost_of_pass,
    sim_economics,
    sim_hardening,
    sim_keyenv,
    sim_matrix,
    sim_scorecard,
    sim_scorecard_reliability,
    sim_sentinel_budget,
    sim_spend,
    sim_spend_preview,
)
from campaign.sim_base import Run, Violation
from campaign.sim_checks import (
    check_ledger_end,
    check_ledger_void_and_orphan_settle,
    check_merge_end,
    check_purity,
    check_reserve_union,
    check_status_end,
    run_phases,
)
from campaign.sim_driver import Sim
from campaign.sim_fixture import TWIN_SUFFIX, plan_data, scenario, toml_text, write_supply
from campaign.sim_plan import check_backend, check_examples, check_schema

_REGRESSIONS = Path(__file__).with_name("sim_regressions.json")
_FIXED_SEEDS = range(128)
_MAX_REGRESSIONS = 512
_MAX_SEED = 2**64 - 1
_DEFAULT_HUNT_SEED = 1_124_007
_RESERVE_UNION_SEED = 1_124_008
_MUTATION_SEED = 1_124_009
_SEEDED_BUGS = (sim_spend.MUTATIONS | sim_cost.MUTATIONS | sim_keyenv.MUTATIONS
                | sim_admission.MUTATIONS | sim_matrix.MUTATIONS | sim_scorecard_reliability.MUTATIONS
                | sim_economics.MUTATIONS)
_MAX_HUNT_SEEDS = 1_000_000
_ADMISSION_SEED = 1_124_010
_MATRIX_SEED = 1_124_011
_SCORECARD_SEED = 1_124_012
_ECONOMICS_SEED = 1_124_015


def _run_seed(seed: int) -> Run:
    assert 0 <= seed <= _MAX_SEED
    run, rng, case = Run(seed), Random(seed), scenario(seed)
    run.case = f"lanes {len(case.lanes)} arms {len(case.arms)} probe {case.probe_mode}"
    with TemporaryDirectory(prefix="campaign-sim-") as directory:
        root = Path(directory)
        check_schema(run, case, root, rng)
        check_examples(run)
        write_supply(case, root)
        (root / "plan.toml").write_text(toml_text(plan_data(case, root)), encoding="utf-8")
        if case.twin:
            (root / f"plan{TWIN_SUFFIX}.toml").write_text(toml_text(plan_data(case, root, True)), encoding="utf-8")
        sim = Sim(run, case, root)
        if seed == _RESERVE_UNION_SEED:
            check_reserve_union(run, case, sim.plan(), root)
        check_purity(sim)
        check_backend(run, sim.plan())
        run_phases(sim)
        check_ledger_end(sim)
        check_status_end(sim)
        check_merge_end(sim)
        sim_spend.scenario(run, seed, root / "spend")
        sim_spend_preview.replay(run, seed, root / "spend-preview")
        sim_cost.replay(run, seed, root / "cost")
        sim_cost_of_pass.replay(run, seed)
        sim_alloc.replay(run, seed)
        sim_keyenv.replay(run, seed, root / "keyenv")
        sim_sentinel_budget.replay(run, seed)
        if seed == _ADMISSION_SEED:
            sim_admission.replay(run, seed, root / "admission")
        if seed == _MATRIX_SEED:
            sim_matrix.replay(run, seed, root / "matrix")
        if seed == _SCORECARD_SEED:
            sim_scorecard.replay(run, seed, root / "scorecard")
        if seed == _ECONOMICS_SEED:
            sim_economics.exercise_economics_cli(run, seed, root / "economics")
        if sim_scorecard_reliability.selects(seed):
            sim_scorecard_reliability.replay(run, seed, root / "reliability")
        if seed == 0:
            check_ledger_void_and_orphan_settle(run, root)
            sim_hardening.replay(run, root / "hardening", sim.plan())
    return run


class Regression(TypedDict):
    seed: int
    step: str
    invariant: str
    detail: str
    known: bool


def _regressions() -> list[Regression]:
    rows = json.loads(_REGRESSIONS.read_bytes())
    assert isinstance(rows, list) and len(rows) <= _MAX_REGRESSIONS
    for row in rows:
        assert type(row["seed"]) is int and 0 <= row["seed"] <= _MAX_SEED
        assert isinstance(row["step"], str) and row["step"]
        assert isinstance(row["invariant"], str) and row["invariant"]
        assert isinstance(row["detail"], str) and type(row["known"]) is bool
    return rows


def _signature(failure: Violation | Regression) -> tuple[str, str, str]:
    if isinstance(failure, Violation):
        return failure.step, failure.invariant, failure.detail
    return failure["step"], failure["invariant"], failure["detail"]


def _check() -> int:
    started = time.monotonic()
    rows = _regressions()
    seeds = list(dict.fromkeys((*(row["seed"] for row in rows), *_FIXED_SEEDS, _MATRIX_SEED, _ECONOMICS_SEED,
                                *sim_scorecard_reliability.SEEDS)))
    known = {_signature(row) for row in rows if row["known"]}
    shown: set[tuple[str, str, str]] = set()
    checks = unexpected = expected = 0
    for seed in seeds:
        result = _run_seed(seed)
        checks += result.checks
        for failure in result.failures:
            key = _signature(failure)
            is_known = key in known
            expected += is_known
            unexpected += not is_known
            if key not in shown:
                shown.add(key)
                print(f"{'Known regression' if is_known else 'Failure'}: {failure}",
                      file=sys.stdout if is_known else sys.stderr)
    missed = _mutate(sorted(_SEEDED_BUGS), _MUTATION_SEED)
    print(f"Seeds: {len(seeds)}. Invariants checked: {checks}. Unexpected violations: {unexpected}. "
          f"Known violations: {expected}. Seeded bugs caught: {len(_SEEDED_BUGS) - missed} of "
          f"{len(_SEEDED_BUGS)}. Time: {time.monotonic() - started:.2f} s.")
    return int(unexpected > 0 or missed > 0)


def _mutate(names: list[str], seed: int) -> int:
    missed = 0
    for name in names:
        run = Run(seed)
        with TemporaryDirectory(prefix="campaign-sim-") as directory:
            path = Path(directory)
            if name in sim_cost.MUTATIONS:
                sim_cost.replay(run, seed, path / "cost", name)
            elif name in sim_keyenv.MUTATIONS:
                sim_keyenv.replay(run, seed, path / "keyenv", name)
            elif name in sim_admission.MUTATIONS:
                sim_admission.replay(run, seed, path / "admission", name)
            elif name in sim_matrix.MUTATIONS:
                sim_matrix.replay(run, seed, path / "matrix", name)
            elif name in sim_scorecard_reliability.MUTATIONS:
                sim_scorecard_reliability.replay(run, seed, path / "reliability", name)
            elif name in sim_economics.MUTATIONS:
                sim_economics.exercise_economics_cli(run, seed, path / "economics", name)
            else:
                sim_spend.scenario(run, seed, path / "spend", name)
        fired = sorted({failure.invariant for failure in run.failures})
        expected = _SEEDED_BUGS[name]
        missed += expected not in fired
        print(f"Seeded bug {name} at seed {seed}: {'caught' if expected in fired else 'missed'} by {expected}; "
              f"violated invariants: {', '.join(fired) or 'none'}.")
    return missed


def _record(rows: list[Regression], seed: int, new: list[Violation]) -> None:
    seen = {(row["seed"], _signature(row)) for row in rows}
    for failure in new:
        if (seed, _signature(failure)) not in seen:
            rows.append({"seed": seed, "step": failure.step, "invariant": failure.invariant,
                         "detail": failure.detail, "known": False})
        print(f"Failure: {failure}", file=sys.stderr)
    assert len(rows) <= _MAX_REGRESSIONS
    with TemporaryDirectory(prefix=".campaign-sim-", dir=_REGRESSIONS.parent) as directory:
        staged = Path(directory) / _REGRESSIONS.name
        staged.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
        staged.replace(_REGRESSIONS)


def _hunt(seconds: int, start_seed: int) -> int:
    started = time.monotonic()
    chooser = Random(start_seed)
    rows = _regressions()
    known = {_signature(row) for row in rows if row["known"]}
    seed = start_seed
    explored = 0
    for explored in range(1, _MAX_HUNT_SEEDS + 1):
        result = _run_seed(seed)
        new = [failure for failure in result.failures if _signature(failure) not in known]
        if new:
            _record(rows, seed, new)
            print(f"Seeds explored: {explored}. New violations: {len(new)}. Start seed: {start_seed}.")
            return 1
        if time.monotonic() - started >= seconds:
            break
        seed = chooser.getrandbits(64)
    print(f"Seeds explored: {explored}. No new violations. Start seed: {start_seed}. "
          f"Time: {time.monotonic() - started:.2f} s.")
    return 0


def _replay(seed: int) -> int:
    result = _run_seed(seed)
    for failure in result.failures:
        print(f"Failure: {failure}", file=sys.stderr)
    print(f"Seed: {seed}. Case: {result.case}. Invariants checked: {result.checks}.")
    return int(bool(result.failures))


def _seed(value: str) -> int:
    seed = int(value)
    if not 0 <= seed <= _MAX_SEED:
        raise argparse.ArgumentTypeError("use an unsigned 64-bit seed")
    return seed


def _seconds(value: str) -> int:
    seconds = int(value)
    if not 1 <= seconds <= 86_400:
        raise argparse.ArgumentTypeError("use a duration between 1 and 86400 seconds")
    return seconds


def _bug(value: str) -> str:
    if value not in _SEEDED_BUGS:
        raise argparse.ArgumentTypeError(f"use one of {', '.join(sorted(_SEEDED_BUGS))}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m campaign.sim")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="replay fixed and recorded seeds")
    hunt = commands.add_parser("hunt", help="search for and record new violations")
    hunt.add_argument("--seconds", type=_seconds, required=True)
    hunt.add_argument("--start-seed", type=_seed, default=_DEFAULT_HUNT_SEED)
    replay = commands.add_parser("replay", help="replay a single seed")
    replay.add_argument("seed", type=_seed)
    mutate = commands.add_parser("mutate", help="inject seeded campaign bugs and show the invariant that catches each")
    mutate.add_argument("names", nargs="*", type=_bug, metavar="BUG", help=", ".join(sorted(_SEEDED_BUGS)))
    mutate.add_argument("--seed", type=_seed, default=_MUTATION_SEED)
    args = parser.parse_args(argv)
    if args.command == "check":
        return _check()
    if args.command == "hunt":
        return _hunt(args.seconds, args.start_seed)
    if args.command == "mutate":
        return int(_mutate(args.names or sorted(_SEEDED_BUGS), args.seed) > 0)
    assert args.command == "replay"
    return _replay(args.seed)


if __name__ == "__main__":
    sys.exit(main())
