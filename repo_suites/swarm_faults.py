from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path
from typing import Any

from . import seed_shrink as dst
from .rt_common import canon

SCHEMA = 1
MAX_SEED = (1 << 63) - 1
MAX_BATCHES = 64
MAX_BATCH_SIZE = 64
MAX_RUNS = 512
DEFAULT_BATCHES = 4
DEFAULT_BATCH_SIZE = 16
Kinds = tuple[str, ...]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.swarm_faults",
        description="Rank seeded fault subsets against matched uniform fault simulations.",
    )
    parser.add_argument("--seed", type=dst._bounded_int(0, MAX_SEED), default=0,
                        help="first simulation seed; subsequent runs use consecutive seeds")
    parser.add_argument("--batches", type=dst._bounded_int(1, MAX_BATCHES), default=DEFAULT_BATCHES)
    parser.add_argument("--batch-size", type=dst._bounded_int(1, MAX_BATCH_SIZE), default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--policy", choices=dst.POLICIES, default=dst.DEFAULT_POLICY)
    parser.add_argument("--seats", type=dst._bounded_int(1, dst.MAX_SEATS), default=dst.DEFAULT_SEATS)
    parser.add_argument("--steps", type=dst._bounded_int(1, dst.MAX_STEPS), default=dst.DEFAULT_STEPS)
    parser.add_argument("--per-mille", type=dst._bounded_int(0, 1000), default=dst.DEFAULT_PER_MILLE,
                        help="fault probability before subset filtering, identical in both arms")
    parser.add_argument("--budget", type=dst._bounded_int(0, dst.MAX_BUDGET), default=dst.DEFAULT_BUDGET)
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if either arm finds invariant violations")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def fault_kinds(cfg: dst.Config) -> Kinds:
    return tuple(sorted(f"{route}:{phase}" for route in cfg.routes for phase in dst.PHASES))


def choose_subset(seed: int, kinds: Kinds) -> Kinds:
    assert 0 <= seed <= MAX_SEED
    assert 2 <= len(kinds) <= dst.MAX_ROUTES * len(dst.PHASES)
    assert tuple(sorted(set(kinds))) == kinds
    rng = random.Random(f"swarm-faults|{seed}")
    count = rng.randrange(1, len(kinds))
    subset = tuple(sorted(rng.sample(kinds, count)))
    assert 0 < len(subset) < len(kinds)
    return subset


def subset_chooser(cfg: dst.Config, subset: Kinds) -> dst.Chooser:
    enabled = frozenset(subset)
    assert enabled <= set(fault_kinds(cfg)) and len(enabled) == len(subset)
    uniform = dst.seed_chooser(cfg)

    def choose(seat: str, route: str, key: str) -> str | None:
        phase = uniform(seat, route, key)
        return phase if phase is not None and f"{route}:{phase}" in enabled else None

    return choose


def _outcome(outcome: dst.Outcome) -> dict[str, Any]:
    return {
        "faults": len(outcome.faults),
        "fault_kinds": sorted({f"{route}:{phase}" for _, route, _, phase in outcome.faults}),
        "violations": sorted({kind for _, kind in outcome.violations}),
        "violation_count": len(outcome.violations),
        "digest": outcome.digest,
    }


def _paired_run(cfg: dst.Config, kinds: Kinds) -> dict[str, Any]:
    subset = choose_subset(cfg.seed, kinds)
    uniform = _outcome(dst.simulate(cfg, dst.seed_chooser(cfg)))
    swarm = _outcome(dst.simulate(cfg, subset_chooser(cfg, subset)))
    assert set(swarm["fault_kinds"]) <= set(subset)
    assert set(uniform["fault_kinds"]) <= set(kinds)
    return {"seed": cfg.seed, "subset": list(subset), "uniform": uniform, "swarm": swarm}


@dataclass
class _Aggregate:
    seeds: list[int]
    swarm: set[str]
    uniform: set[str]
    swarm_faults: int = 0
    uniform_faults: int = 0

    def add(self, row: dict[str, Any]) -> None:
        assert len(self.seeds) < MAX_RUNS
        self.seeds.append(row["seed"])
        self.swarm.update(row["swarm"]["violations"])
        self.uniform.update(row["uniform"]["violations"])
        self.swarm_faults += row["swarm"]["faults"]
        self.uniform_faults += row["uniform"]["faults"]

    def report(self) -> dict[str, Any]:
        assert 0 < len(self.seeds) <= MAX_RUNS
        return {
            "seeds": self.seeds,
            "runs": len(self.seeds),
            "swarm": {"violations": sorted(self.swarm), "distinct": len(self.swarm), "faults": self.swarm_faults},
            "uniform": {"violations": sorted(self.uniform), "distinct": len(self.uniform), "faults": self.uniform_faults},
            "delta": len(self.swarm) - len(self.uniform),
            "swarm_only": sorted(self.swarm - self.uniform),
            "uniform_only": sorted(self.uniform - self.swarm),
        }


def _summarize(batches: Sequence[Sequence[dict[str, Any]]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    total = _Aggregate([], set(), set())
    groups: dict[Kinds, _Aggregate] = {}
    for batch in batches:
        for row in batch:
            kinds = tuple(row["subset"])
            if kinds not in groups:
                groups[kinds] = _Aggregate([], set(), set())
            groups[kinds].add(row)
            total.add(row)
    ranking: list[dict[str, Any]] = [{"subset": list(kinds), **group.report()} for kinds, group in groups.items()]
    ranking.sort(key=lambda row: (-row["swarm"]["distinct"], -row["delta"], row["subset"]))
    for rank, row in enumerate(ranking, 1):
        row["rank"] = rank
    assert sum(row["runs"] for row in ranking) == len(total.seeds)
    return total.report(), ranking


def build_report(
    cfg: dst.Config, batches: int = DEFAULT_BATCHES, batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    assert type(batches) is int and 1 <= batches <= MAX_BATCHES
    assert type(batch_size) is int and 1 <= batch_size <= MAX_BATCH_SIZE
    runs = batches * batch_size
    if runs > MAX_RUNS:
        raise ValueError(f"at most {MAX_RUNS} paired simulations are allowed")
    if cfg.seed + runs - 1 > MAX_SEED:
        raise ValueError(f"last simulation seed must not exceed {MAX_SEED}")
    kinds = fault_kinds(cfg)
    results: list[list[dict[str, Any]]] = []
    for batch in range(batches):
        first = cfg.seed + batch * batch_size
        results.append([_paired_run(replace(cfg, seed=seed), kinds) for seed in range(first, first + batch_size)])
    total, ranking = _summarize(results)
    assert total["runs"] == runs and total["seeds"] == list(range(cfg.seed, cfg.seed + runs))
    return {
        "schema": SCHEMA,
        "config": cfg.as_dict(),
        "fault_kinds": list(kinds),
        "uniform_mix": "all declared route/phase kinds",
        "swarm_mix": "seeded nonempty proper subset; excluded faults suppressed",
        "batch_size": batch_size,
        "batch_count": batches,
        "batches": [{"index": index, "runs": rows} for index, rows in enumerate(results)],
        "summary": total,
        "ranking": ranking,
        "ok": not total["swarm"]["distinct"] and not total["uniform"]["distinct"],
    }


def format_text(report: dict[str, Any]) -> str:
    total = report["summary"]
    lines = [
        f"swarm faults policy={report['config']['policy']} seed={report['config']['seed']} "
        f"batches={report['batch_count']} batch_size={report['batch_size']}",
        f"uniform mix: {report['uniform_mix']}",
        f"swarm mix: {report['swarm_mix']}",
        f"paired runs={total['runs']} swarm distinct={total['swarm']['distinct']} "
        f"uniform distinct={total['uniform']['distinct']} delta={total['delta']}",
    ]
    for row in report["ranking"]:
        lines.append(
            f"rank={row['rank']} subset={','.join(row['subset'])} runs={row['runs']} "
            f"swarm distinct={row['swarm']['distinct']} uniform distinct={row['uniform']['distinct']} "
            f"delta={row['delta']} swarm violations={','.join(row['swarm']['violations']) or 'none'} "
            f"uniform violations={','.join(row['uniform']['violations']) or 'none'}"
        )
    lines.append(f"ok={str(report['ok']).lower()}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = dst.Config(args.seed, args.policy, args.seats, args.steps, args.per_mille, args.budget)
        report = build_report(cfg, args.batches, args.batch_size)
        text = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_chooser() -> None:
    cfg = dst.Config(17, policy="exactly-once", steps=32, per_mille=1000)
    kinds = fault_kinds(cfg)
    uniform = dst.simulate(cfg, dst.seed_chooser(cfg))
    assert len(uniform.faults) == cfg.steps
    assert not uniform.violations
    assert dst.simulate(cfg, subset_chooser(cfg, kinds)) == uniform
    assert not dst.simulate(cfg, subset_chooser(cfg, ())).faults
    for kind in kinds:
        subset = (kind,)
        outcome = dst.simulate(cfg, subset_chooser(cfg, subset))
        assert outcome.faults == tuple(fault for fault in uniform.faults if f"{fault[1]}:{fault[3]}" == kind)
        assert outcome.faults and not outcome.violations
    chosen = [choose_subset(seed, kinds) for seed in range(16)]
    assert len(set(chosen)) > 1
    assert all(0 < len(subset) < len(kinds) and set(subset) <= set(kinds) for subset in chosen)
    assert chosen == [choose_subset(seed, kinds) for seed in range(16)]


def _dst_report() -> None:
    cfg = dst.Config(3, policy="no-retry", steps=24, per_mille=1000)
    report = build_report(cfg, 2, 8)
    assert report == build_report(cfg, 2, 8)
    rows = [row for batch in report["batches"] for row in batch["runs"]]
    assert len(rows) == 16 and [row["seed"] for row in rows] == list(range(3, 19))
    assert report["summary"] == build_report(cfg, 1, 16)["summary"]
    assert report["ranking"] == build_report(cfg, 1, 16)["ranking"]
    assert report["summary"]["uniform"]["violations"] == ["lost_effect", "unacked_effect"]
    assert report["summary"]["uniform"]["faults"] == cfg.steps * len(rows)
    assert not report["ok"] and len(report["ranking"]) > 1
    for rank, group in enumerate(report["ranking"], 1):
        matches = [row for row in rows if row["subset"] == group["subset"]]
        assert group["rank"] == rank and group["seeds"] == [row["seed"] for row in matches]
        for arm in ("swarm", "uniform"):
            expected = sorted({kind for row in matches for kind in row[arm]["violations"]})
            assert group[arm]["violations"] == expected and group[arm]["distinct"] == len(expected)
            assert group[arm]["faults"] == sum(row[arm]["faults"] for row in matches)
        assert group["delta"] == group["swarm"]["distinct"] - group["uniform"]["distinct"]
    scores = [(-row["swarm"]["distinct"], -row["delta"], row["subset"]) for row in report["ranking"]]
    assert scores == sorted(scores)
    safe = build_report(replace(cfg, policy="exactly-once"), 2, 8)
    assert safe["ok"] and safe["summary"]["swarm"]["faults"] > 0
    quiet = build_report(replace(cfg, per_mille=0), 1, 2)
    assert quiet["ok"] and quiet["summary"]["uniform"]["faults"] == quiet["summary"]["swarm"]["faults"] == 0


def _dst_cli(root: Path) -> None:
    args = ("--seed", "5", "--batches", "2", "--batch-size", "2", "--steps", "16", "--per-mille", "1000")
    code, output, errors = _capture(("--help",))
    assert code == 0 and "--batch-size" in output and errors == ""
    code, output, errors = _capture((*args, "--policy", "exactly-once", "--strict"))
    assert code == 0 and "rank=1" in output and "ok=true" in output and errors == ""
    target = root / "reports" / "swarm.json"
    failing = (*args, "--policy", "no-retry", "--json")
    code, output, errors = _capture((*failing, "--strict", "--out", str(target)))
    assert code == 1 and errors == "" and output == target.read_text(encoding="utf-8")
    report = json.loads(output)
    assert output == canon(report) + "\n" and not report["ok"] and report["summary"]["runs"] == 4
    assert _capture(failing) == (0, output, "")
    for invalid in (
        ("--seed", "-1"), ("--batches", "0"), ("--batch-size", "65"), ("--steps", "0"),
        ("--batches", "64", "--batch-size", "64"), ("--seed", str(MAX_SEED), "--batch-size", "2"),
        ("--per-mille", "1001"), ("--policy", "invalid"),
    ):
        code, output, errors = _capture(invalid)
        assert code == 2 and output == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_chooser()
    _dst_report()
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
