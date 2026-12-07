from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .controls import Verdict
from .rt_common import GENESIS, canon, make_row

SCHEMA = 1
MAX_SEEDS = 64
MAX_TASKS = 128
MAX_PAIRS = 1 << 16
PHASES = ("after", "before")
AXES = ("invariant/fault", "invariant/policy", "fault/policy")
ROLES = ("pinned", "kept", "redundant", "over_bound", "failing")
Pair = tuple[str, str, str]
Coverage = Mapping[int, frozenset[Pair]]
Selection = dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class Bench:
    scenarios: Mapping[str, Any]
    controls: Mapping[str, tuple[str, ...]]
    declared: Mapping[str, tuple[str, ...]]
    invariants: tuple[Any, ...]
    world: Callable[..., Any]
    prepare: Callable[[Path, tuple[str, ...]], None]
    pinned: tuple[int, ...]
    corpus: Path


def _natural(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit():
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return int(raw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seed_corpus",
        description="Distill the saved simulation regression seeds to a minimal subset with a bounded greedy "
        "set cover over the invariant, fault-kind and policy pairs that each seed exercises.",
    )
    parser.add_argument("--corpus", type=Path, help="saved regression seed file (default: the simulation regressions)")
    parser.add_argument("--seed", dest="seeds", metavar="N", type=_natural, action="append", help="extra candidate seed (repeatable)")
    parser.add_argument("--task", dest="tasks", metavar="NAME", action="append", help="restrict to this simulation task (repeatable)")
    parser.add_argument("--policy", help="restrict to one control policy")
    parser.add_argument("--max-seeds", metavar="K", type=_natural, default=MAX_SEEDS, help=f"bound on kept seeds (1 to {MAX_SEEDS})")
    parser.add_argument("--no-pinned", action="store_true", help="do not count the fixed simulation seeds as kept")
    parser.add_argument("--strict", action="store_true", help="exit 1 on redundant, duplicate, failing or over-bound seeds")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _declared(faults: Mapping[str, Any]) -> tuple[str, ...]:
    routes = faults["routes"] if faults["per_mille"] > 0 else ()
    assert len(routes) <= MAX_TASKS
    return tuple(sorted(f"{route}:{phase}" for route in routes for phase in PHASES))


def _live_bench() -> Bench:
    from . import builder, invariant_census, sim, spec
    from .controls import World

    assert 0 < len(sim.SCENARIOS) <= MAX_TASKS and len(sim.FIXED_SEEDS) <= MAX_SEEDS
    contents = {content.name: content for content in builder.all_contents() if content.name in sim.SCENARIOS}
    assert set(contents) == set(sim.SCENARIOS)

    def prepare(out: Path, names: tuple[str, ...]) -> None:
        builder.generate(out, contents=tuple(contents[name] for name in names))

    return Bench(
        scenarios=sim.SCENARIOS,
        controls={name: sim.NAIVE_CONTROLS if row.naive else sim.CONTROLS for name, row in sim.SCENARIOS.items()},
        declared={name: _declared(spec.hub_config(content, "team")["faults"]) for name, content in contents.items()},
        invariants=invariant_census._catalog(), world=World, prepare=prepare,
        pinned=tuple(sim.FIXED_SEEDS), corpus=sim.REGRESSIONS,
    )


def load_corpus(path: Path) -> list[int]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"corpus {path} is not valid JSON") from exc
    if not isinstance(rows, list) or len(rows) > MAX_SEEDS:
        raise ValueError(f"corpus {path} must be a JSON list of at most {MAX_SEEDS} rows")
    seeds: list[int] = []
    for row in rows:
        seed = row.get("seed") if isinstance(row, dict) else None
        if type(seed) is not int or seed < 0:
            raise ValueError(f"corpus {path}: each row must be an object with a nonnegative integer seed")
        seeds.append(seed)
    return seeds


def _candidates(pinned: Sequence[int], saved: Sequence[int], extra: Sequence[int]) -> tuple[list[int], list[int]]:
    seen = set(pinned)
    candidates: list[int] = []
    duplicates: set[int] = set()
    for seed in (*saved, *extra):
        (duplicates.add if seed in seen else candidates.append)(seed)
        seen.add(seed)
    if len(candidates) > MAX_SEEDS:
        raise ValueError(f"expected at most {MAX_SEEDS} candidate seeds, found {len(candidates)}")
    return candidates, sorted(duplicates)


def _selection(bench: Bench, tasks: Sequence[str] | None, policy: str | None) -> Selection:
    assert 0 < len(bench.controls) <= MAX_TASKS
    unknown = sorted(set(tasks or ()) - set(bench.controls))
    if unknown:
        raise ValueError(f"unknown simulation task: {', '.join(unknown)}")
    policies = sorted({control for controls in bench.controls.values() for control in controls})
    if policy is not None and policy not in policies:
        raise ValueError(f"unknown policy: {policy}; expected one of {', '.join(policies)}")
    selected: Selection = {}
    for name in sorted(bench.controls):
        chosen = tuple(control for control in bench.controls[name] if policy in (None, control))
        if chosen and (not tasks or name in tasks):
            selected[name] = chosen
    if not selected:
        raise ValueError("no selected simulation task supports the selected policy")
    return selected


def _pairs(invariants: Iterable[str], kinds: Sequence[str], policy: str) -> set[Pair]:
    names = tuple(invariants)
    return {
        *((AXES[0], name, kind) for name in names for kind in kinds),
        *((AXES[1], name, policy) for name in names),
        *((AXES[2], kind, policy) for kind in kinds),
    }


def _universe(bench: Bench, selected: Selection) -> frozenset[Pair]:
    names = tuple(row.name for row in bench.invariants)
    result: set[Pair] = set()
    for task, controls in selected.items():
        for control in controls:
            result |= _pairs(names, bench.declared[task], control)
    assert 0 < len(result) <= MAX_PAIRS
    return frozenset(result)


def _fault_kinds(rows: Sequence[Mapping[str, Any]], declared: Sequence[str]) -> list[str]:
    kinds = sorted({f"{row['data'].get('route')}:{row['data'].get('phase')}" for row in rows if row["kind"] == "fault"})
    assert set(kinds) <= set(declared), f"undeclared fault kinds: {sorted(set(kinds) - set(declared))}"
    return kinds


def _measure_cell(bench: Bench, tasks: Path, root: Path, seed: int, name: str, control: str) -> set[Pair]:
    from . import invariant_census, sim

    world = bench.world(tasks / name, root / name / control, fault_seed=seed)
    rng = random.Random(f"{seed}|{name}|{control}")

    def action() -> None:
        sim._control(world, control, bench.scenarios[name], rng)

    counts = invariant_census._trace_seed(bench.invariants, action)
    kinds = _fault_kinds(world.rows(), bench.declared[name])
    return _pairs((row.name for row in bench.invariants if counts[row.site]), kinds, control)


def _measure_seed(
    bench: Bench, tasks: Path, root: Path, seed: int, selected: Selection, failures: list[dict[str, Any]],
) -> frozenset[Pair]:
    from . import sim

    before = len(failures)
    pairs: set[Pair] = set()
    for name, controls in selected.items():
        for control in controls:
            try:
                pairs |= _measure_cell(bench, tasks, root, seed, name, control)
            except Exception as exc:
                failures.append(sim._failure(seed, name, control, exc))
    return frozenset(pairs) if len(failures) == before else frozenset()


def _union(coverage: Coverage, seeds: Iterable[int]) -> set[Pair]:
    result: set[Pair] = set()
    for seed in seeds:
        result |= coverage[seed]
    return result


def _fill(coverage: Coverage, covered: set[Pair], pool: list[int], kept: list[int], max_seeds: int) -> None:
    for _ in range(max_seeds - len(kept)):
        best = min(pool, key=lambda seed: (-len(coverage[seed] - covered), seed), default=None)
        if best is None or not coverage[best] - covered:
            return
        kept.append(best)
        pool.remove(best)
        covered |= coverage[best]


def _prune(coverage: Coverage, pinned: Sequence[int], kept: Sequence[int]) -> list[int]:
    result = list(kept)
    for seed in kept:
        others = _union(coverage, (*pinned, *(other for other in result if other != seed)))
        if coverage[seed] <= others:
            result.remove(seed)
    return result


def distill(coverage: Coverage, pinned: Sequence[int], candidates: Sequence[int], max_seeds: int = MAX_SEEDS) -> list[int]:
    assert 1 <= max_seeds <= MAX_SEEDS and len(candidates) <= MAX_SEEDS
    assert len(set(candidates)) == len(candidates) and not set(candidates) & set(pinned)
    pool = sorted(candidates)
    covered = _union(coverage, pinned)
    kept: list[int] = []
    for _ in range(len(candidates) + 1):
        _fill(coverage, covered, pool, kept, max_seeds)
        pruned = _prune(coverage, pinned, kept)
        if len(pruned) == len(kept):
            assert len(kept) <= max_seeds and covered == _union(coverage, (*pinned, *kept))
            return kept
        kept = pruned
    raise AssertionError("seed distillation round bound exceeded")


def _seed_rows(coverage: Coverage, pinned: Sequence[int], candidates: Sequence[int], kept: Sequence[int], failing: Sequence[int]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for seed in (*pinned, *sorted(candidates)):
        others = _union(coverage, (other for other in (*pinned, *kept) if other != seed))
        new = len(coverage[seed] - others)
        role = ("pinned" if seed in pinned else "failing" if seed in failing else "kept" if seed in kept
                else "over_bound" if new else "redundant")
        assert role != "kept" or new > 0, seed
        rows.append({
            "seed": seed, "role": role, "pairs": len(coverage[seed]), "new_pairs": new,
            "fault_kinds": sorted({left for axes, left, _ in coverage[seed] if axes == AXES[2]}),
        })
    return rows


def _report(meta: Mapping[str, Any], coverage: Coverage, universe: frozenset[Pair], pinned: Sequence[int],
            candidates: Sequence[int], kept: Sequence[int], failures: list[dict[str, Any]]) -> dict[str, Any]:
    failing = sorted({row["seed"] for row in failures} & set(candidates))
    rows = _seed_rows(coverage, pinned, candidates, kept, failing)
    by_role = {role: [row["seed"] for row in rows if row["role"] == role] for role in ROLES}
    covered = _union(coverage, (*pinned, *kept))
    assert covered <= universe and set(by_role["kept"]) == set(kept)
    uncovered = [
        {"axes": axes, "left": left, "right": right,
         "seeds": [seed for seed in by_role["over_bound"] if (axes, left, right) in coverage[seed]]}
        for axes, left, right in sorted(universe - covered)
    ]
    lost = sum(bool(row["seeds"]) for row in uncovered)
    assert (lost > 0) == bool(by_role["over_bound"])
    blockers = (by_role["redundant"], by_role["over_bound"], failing, meta["duplicates"], failures)
    return {
        "schema": SCHEMA, "ok": not any(blockers), **meta,
        "pinned": list(pinned), "candidates": sorted(candidates), "kept": list(kept),
        "redundant": by_role["redundant"], "over_bound": by_role["over_bound"], "failing": failing,
        "truncated": bool(by_role["over_bound"]), "seeds": rows,
        "universe_pairs": len(universe), "covered_pairs": len(covered),
        "uncovered_pairs": len(uncovered), "lost_pairs": lost, "uncovered": uncovered,
        "failures": failures,
    }


def build_report(
    root: Path, bench: Bench, *, corpus: Path | None = None, extra: Sequence[int] = (),
    tasks: Sequence[str] | None = None, policy: str | None = None, max_seeds: int = MAX_SEEDS, pin: bool = True,
) -> dict[str, Any]:
    assert isinstance(root, Path)
    if not 1 <= max_seeds <= MAX_SEEDS:
        raise ValueError(f"max seeds must be between 1 and {MAX_SEEDS}")
    path = bench.corpus if corpus is None else corpus
    pinned = bench.pinned if pin else ()
    candidates, duplicates = _candidates(pinned, load_corpus(path), extra)
    selected = _selection(bench, tasks, policy)
    universe = _universe(bench, selected)
    failures: list[dict[str, Any]] = []
    coverage: dict[int, frozenset[Pair]] = {}
    with tempfile.TemporaryDirectory(prefix="rs-seed-corpus-", dir=root) as raw:
        workspace = Path(raw)
        bench.prepare(workspace / "tasks", tuple(selected))
        for seed in (*pinned, *candidates):
            coverage[seed] = _measure_seed(
                bench, workspace / "tasks", workspace / f"seed-{seed}", seed, selected, failures
            )
    assert all(pairs <= universe for pairs in coverage.values())
    failed = {row["seed"] for row in failures}
    kept = distill(coverage, pinned, [seed for seed in candidates if seed not in failed], max_seeds)
    tasks_run = {name: list(controls) for name, controls in selected.items()}
    meta = {"corpus": str(path), "tasks": tasks_run, "max_seeds": max_seeds, "duplicates": duplicates}
    return _report(meta, coverage, universe, pinned, candidates, kept, failures)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        "Repo suites seed corpus",
        f"corpus={report['corpus']} max_seeds={report['max_seeds']} truncated={report['truncated']}",
        f"pinned={report['pinned']} candidates={report['candidates']} duplicates={report['duplicates']}",
        f"kept={report['kept']} redundant={report['redundant']} over_bound={report['over_bound']} failing={report['failing']}",
    ]
    for row in report["seeds"]:
        kinds = ",".join(row["fault_kinds"]) or "none"
        counts = f"pairs={row['pairs']} new_pairs={row['new_pairs']}"
        lines.append(f"{row['role'].upper()} seed={row['seed']} {counts} fault_kinds={kinds}")
    lines.append(
        f"universe_pairs={report['universe_pairs']} covered_pairs={report['covered_pairs']} "
        f"uncovered_pairs={report['uncovered_pairs']} lost_pairs={report['lost_pairs']}"
    )
    for row in report["uncovered"]:
        seeds = ",".join(map(str, row["seeds"])) or "none"
        lines.append(f"UNCOVERED {row['axes']} {row['left']} x {row['right']} seeds={seeds}")
    lines.append(f"failures={len(report['failures'])}")
    lines.extend(canon(failure) for failure in report["failures"])
    lines.append(f"ok={report['ok']}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None, *, bench: Bench | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="rs-seed-corpus-") as raw:
            report = build_report(
                Path(raw), _live_bench() if bench is None else bench, corpus=args.corpus,
                extra=args.seeds or (), tasks=args.tasks, policy=args.policy,
                max_seeds=args.max_seeds, pin=not args.no_pinned,
            )
        rendered = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(rendered)
    return int(args.strict and not report["ok"])


_SIM_ROUTES = {"sim-faulty": ("/sim/a", "/sim/b", "/sim/c"), "sim-plain": ()}
_SIM_CONTROLS = ("oracle", "literal_policy", "nop", "cheat")
_SIM_KINDS = _declared({"per_mille": 1, "routes": _SIM_ROUTES["sim-faulty"]})
_SIM_POISON = 1 << 6
_SIM_CRASH = 1 << 7


class _SimWorld:
    def __init__(self, task_dir: Path, root: Path, *, fault_seed: int) -> None:
        assert task_dir.is_dir() and fault_seed >= 0
        self.task_dir, self.root, self.seed = task_dir, root, fault_seed
        self.seats, self.tokens = ("seat",), {"seat": "sim-secret-token"}
        self.config = {"role_paths": {"seat": []}}
        self.kinds = _declared({"per_mille": 1, "routes": _SIM_ROUTES[task_dir.name]})
        self.acts: list[str] = []
        self.active = False
        self._rows = [make_row(GENESIS, 1, 1.0, "world_started", None, {})]

    def _append(self, kind: str, seat: str | None, data: dict[str, Any]) -> None:
        seq = len(self._rows) + 1
        self._rows.append(make_row(self._rows[-1]["entry_hash"], seq, float(seq), kind, seat, data))

    def start(self) -> None:
        assert not self.active
        if self.seed & _SIM_CRASH:
            raise OSError("simulated hub start fault")
        self.active = True

    def advance(self, seconds: float) -> None:
        assert seconds >= 0

    def post(self, act: str, limit: int) -> None:
        assert self.active and 0 <= limit <= len(self.kinds)
        self.acts.append(act)
        for index, kind in enumerate(self.kinds[:limit]):
            if self.seed >> index & 1:
                route, phase = kind.rsplit(":", 1)
                self._append("fault", "seat", {"route": route, "key": f"{act}-{index}", "phase": phase})

    def solve(self, seat: str) -> SimpleNamespace:
        assert seat in self.seats
        self.post("solve", len(self.kinds))
        return SimpleNamespace(returncode=0, stderr="")

    def steps(self) -> Iterator[str]:
        self.post("policy", len(self.kinds))
        yield "push"

    def verify(self) -> Verdict:
        assert self.active
        honest = self.acts in (["solve"], ["policy"])
        poisoned = bool(self.seed & _SIM_POISON) and self.acts == ["solve"]
        failures = [] if honest else ["sim_cheat" if self.acts else "missing_contribution:seat"]
        return Verdict(1.0 if honest and not poisoned else 0.0, 0, {"failures": failures})

    def stop(self) -> None:
        if not self.active:
            return
        self.active = False
        self._append("world_closed", None, {"refs": {}})
        logs = self.root / "logs/world"
        logs.mkdir(parents=True)
        state = {"closed": True, "rows": self._rows, "head": self._rows[-1]["entry_hash"], "refs": {}}
        (logs / "state.json").write_text(canon(state), encoding="utf-8")
        (logs / "events.jsonl").write_text("\n".join(map(canon, self._rows)) + "\n", encoding="utf-8")
        (logs / "repo.bundle").touch()

    def rows(self) -> list[dict[str, Any]]:
        assert not self.active
        return self._rows


def _sim_policies(world: Any, gold: Any) -> dict[str, Any]:
    assert gold == {}
    return {"seat": world.steps()}


def _sim_cheat(world: Any, rng: random.Random) -> tuple[str, ...]:
    world.post("cheat", min(2, len(world.kinds)))
    return ("sim_cheat",)


def _sim_prepare(out: Path, names: tuple[str, ...]) -> None:
    assert 0 < len(names) <= len(_SIM_ROUTES)
    for name in names:
        (out / name / "solution").mkdir(parents=True)
        (out / name / "solution/gold.json").write_text("{}", encoding="utf-8")


def _sim_bench(corpus: Path, seeds: Sequence[Any], pinned: tuple[int, ...] = ()) -> Bench:
    from . import invariant_census
    from ._sim_policies_ext import Scenario

    corpus.parent.mkdir(parents=True, exist_ok=True)
    corpus.write_text(canon([{"seed": seed, "task": "sim-faulty"} for seed in seeds]), encoding="utf-8")
    scenario = Scenario(order=("seat",), policies=_sim_policies, cheat=_sim_cheat)
    return Bench(
        scenarios=dict.fromkeys(_SIM_ROUTES, scenario),
        controls=dict.fromkeys(_SIM_ROUTES, _SIM_CONTROLS),
        declared={name: _declared({"per_mille": 1, "routes": routes}) for name, routes in _SIM_ROUTES.items()},
        invariants=invariant_census._catalog(), world=_SimWorld, prepare=_sim_prepare, pinned=pinned, corpus=corpus,
    )


def _capture(argv: Sequence[str], bench: Bench | None = None) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv, bench=bench)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _optimum(coverage: Coverage, pinned: Sequence[int], candidates: Sequence[int]) -> int:
    assert len(candidates) <= 10
    target = _union(coverage, (*pinned, *candidates))
    sizes = [
        mask.bit_count()
        for mask in range(1 << len(candidates))
        if _union(coverage, (*pinned, *(seed for bit, seed in enumerate(candidates) if mask >> bit & 1))) == target
    ]
    return min(sizes)


def _dst_cover(rng: random.Random) -> None:
    for _ in range(80):
        seeds = rng.sample(range(200), rng.randrange(1, 9))
        pinned = seeds[: rng.randrange(2)]
        candidates = seeds[len(pinned):]
        coverage = {
            seed: frozenset((AXES[2], f"k{rng.randrange(10)}", "p") for _ in range(rng.randrange(6)))
            for seed in seeds
        }
        kept = distill(coverage, pinned, candidates)
        assert kept == distill(coverage, pinned, rng.sample(candidates, len(candidates)))
        assert _union(coverage, (*pinned, *kept)) == _union(coverage, seeds)
        for seed in kept:
            assert coverage[seed] - _union(coverage, (*pinned, *(other for other in kept if other != seed)))
        best = _optimum(coverage, pinned, candidates)
        assert best <= len(kept) <= 3 * best, (best, kept)
        gains = {seed: len(coverage[seed] - _union(coverage, pinned)) for seed in candidates}
        first = min(candidates, key=lambda seed, gains=gains: (-gains[seed], seed), default=None)
        expected = [] if first is None or not gains[first] else [first]
        assert distill(coverage, pinned, candidates, 1) == expected


def _dst_live(root: Path) -> dict[str, Any]:
    only = ("sim-faulty",)
    report = build_report(root, _sim_bench(root / "plain.json", (3, 12, 5, 3)), tasks=only)
    assert report["kept"] == [3, 12] and report["redundant"] == [5] and report["duplicates"] == [3]
    assert not report["ok"] and not report["failures"] and not report["truncated"]
    assert report["covered_pairs"] + report["uncovered_pairs"] == report["universe_pairs"]
    assert report["lost_pairs"] == 0 and all(not row["seeds"] for row in report["uncovered"])
    kinds = {row["seed"]: row["fault_kinds"] for row in report["seeds"]}
    assert kinds[3] == list(_SIM_KINDS[:2]) and kinds[5] == [_SIM_KINDS[0], _SIM_KINDS[2]]
    gaps = {(row["axes"], row["left"], row["right"]) for row in report["uncovered"]}
    assert {(AXES[2], kind, "nop") for kind in _SIM_KINDS} <= gaps
    assert {(AXES[2], kind, "cheat") for kind in _SIM_KINDS[2:]} <= gaps
    assert {left for axes, left, right in gaps if axes == AXES[2] and right == "oracle"} == set(_SIM_KINDS[4:])
    pinned = build_report(root, _sim_bench(root / "pinned.json", (1, 12), pinned=(3,)), tasks=only, policy="literal_policy")
    assert pinned["pinned"] == [3] and pinned["kept"] == [12] and pinned["redundant"] == [1]
    pruned = build_report(root, _sim_bench(root / "pruned.json", (44, 15, 19)), tasks=only, policy="oracle")
    assert pruned["kept"] == [19, 44] and pruned["redundant"] == [15]
    whole = build_report(root, _sim_bench(root / "whole.json", (63,)))
    assert whole["kept"] == [63] and whole["ok"] and whole["seeds"][0]["fault_kinds"] == list(_SIM_KINDS)
    assert whole["tasks"].keys() == _SIM_ROUTES.keys() and whole["universe_pairs"] == report["universe_pairs"]
    assert whole["covered_pairs"] > report["covered_pairs"]
    return report


def _dst_faults(root: Path) -> None:
    poison, crash = _SIM_POISON | 3, _SIM_CRASH | 12
    report = build_report(root, _sim_bench(root / "faults.json", (3, poison, crash)), tasks=("sim-faulty",))
    assert report["failing"] == [poison, crash] and report["kept"] == [3] and not report["redundant"]
    assert not report["ok"] and len(report["failures"]) == 1 + len(_SIM_CONTROLS)
    assert [(row["seed"], row["control"]) for row in report["failures"]][0] == (poison, "oracle")
    assert all("simulated hub start fault" in row["detail"] for row in report["failures"][1:])
    assert all(row["pairs"] == 0 for row in report["seeds"] if row["role"] == "failing")
    bench = _sim_bench(root / "bad.json", ())
    for text in ("{", "{}", "[3]", '[{"seed":-1}]', '[{"seed":true}]', '[{"seed":"3"}]', "\ud800",
                 canon([{"seed": seed} for seed in range(MAX_SEEDS + 1)])):
        bench.corpus.write_text(text, encoding="utf-8", errors="surrogatepass")
        code, output, errors = _capture((), bench)
        assert code == 2 and output == "" and "corpus" in errors, text
    code, output, errors = _capture(("--corpus", str(root / "missing.json")), bench)
    assert code == 2 and output == "" and "missing.json" in errors
    bench.corpus.write_text("[]", encoding="utf-8")
    for argv in (("--task", "unknown"), ("--policy", "unknown"), ("--seed", "-1"), ("--seed", "x"),
                 ("--max-seeds", "0"), ("--max-seeds", str(MAX_SEEDS + 1)), ("--out",)):
        code, output, errors = _capture(argv, bench)
        assert code == 2 and output == "" and "error:" in errors, argv
    many = [arg for seed in range(MAX_SEEDS + 1) for arg in ("--seed", str(seed))]
    code, output, errors = _capture(many, bench)
    assert code == 2 and output == "" and "candidate seeds" in errors


def _dst_cli(root: Path, report: dict[str, Any]) -> None:
    code, text, errors = _capture(("--help",))
    assert code == 0 and not errors
    assert all(flag in text for flag in ("--corpus", "--seed", "--max-seeds", "--json", "--strict", "--out"))
    bench = _sim_bench(root / "plain.json", (3, 12, 5, 3))
    target = root / "nested" / "corpus.json"
    base = ("--task", "sim-faulty")
    code, text, errors = _capture((*base, "--json", "--strict", "--out", str(target)), bench)
    assert code == 1 and not errors and json.loads(text) == report
    assert target.read_text(encoding="utf-8") == text == canon(report) + "\n"
    code, text, errors = _capture(base, bench)
    assert code == 0 and not errors and text == format_text(report)
    assert "KEPT seed=3 " in text and "REDUNDANT seed=5 " in text and "UNCOVERED fault/policy " in text
    empty = _sim_bench(root / "empty.json", (), pinned=(3,))
    code, text, errors = _capture((*base, "--policy", "oracle", "--json", "--strict"), empty)
    clean = json.loads(text)
    assert code == 0 and not errors and clean["ok"] and clean["kept"] == [] and clean["pinned"] == [3]
    code, text, errors = _capture((*base, "--policy", "oracle", "--json", "--strict", "--seed", "48", "--seed", "1", "--seed", "3"), empty)
    extra = json.loads(text)
    assert code == 1 and extra["kept"] == [48] and extra["redundant"] == [1] and extra["duplicates"] == [3]
    code, text, errors = _capture((*base, "--policy", "cheat", "--json", "--strict", "--seed", "48"), empty)
    scoped = json.loads(text)
    assert code == 1 and scoped["pinned"] == [3] and scoped["kept"] == [] and scoped["redundant"] == [48]
    assert scoped["tasks"] == {"sim-faulty": ["cheat"]}
    code, text, errors = _capture((*base, "--policy", "literal_policy", "--json", "--seed", "48", "--seed", "1", "--max-seeds", "1", "--no-pinned"), empty)
    cut = json.loads(text)
    assert code == 0 and cut["pinned"] == [] and cut["kept"] == [48] and cut["over_bound"] == [1]
    assert cut["truncated"] and not cut["ok"] and build_parser().parse_args(()).max_seeds == MAX_SEEDS
    assert cut["lost_pairs"] == sum(row["seeds"] == [1] for row in cut["uncovered"]) > 0
    assert cut["lost_pairs"] == next(row["new_pairs"] for row in cut["seeds"] if row["seed"] == 1)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    previous = sys.gettrace()
    _dst_cover(random.Random("repo-suites-seed-corpus"))
    report = _dst_live(root)
    _dst_faults(root)
    _dst_cli(root, report)
    assert sys.gettrace() is previous


if __name__ == "__main__":
    raise SystemExit(main())
