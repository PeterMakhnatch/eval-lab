from __future__ import annotations

import argparse
import ast
import inspect
import json
import random
import sys
import tempfile
import textwrap
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from types import CodeType, FrameType
from typing import Any
from unittest.mock import patch

from . import builder, sim
from .controls import Verdict, World
from .rt_common import GENESIS, canon, make_row

SCHEMA = 1
MAX_SCENARIOS = 128
MAX_INVARIANTS = 512
CONTROL_NAMES = tuple(sorted(set(sim.CONTROLS) | set(sim.NAIVE_CONTROLS)))
Site = tuple[CodeType, int]


@dataclass(frozen=True)
class Invariant:
    name: str
    expression: str
    site: Site


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.invariant_census",
        description="Count assertion evaluations in seeded simulation control checks (parent process only).",
    )
    parser.add_argument("--seed", type=int, action="append", help="repeatable; default: simulation seeds and regressions")
    parser.add_argument("--task", choices=sorted(sim.SCENARIOS), help="restrict to one team task")
    parser.add_argument("--control", choices=CONTROL_NAMES, help="restrict to one supported control")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on zero-hit invariants or simulation failures")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _catalog() -> tuple[Invariant, ...]:
    assert __debug__, "assertions must be enabled"
    result: list[Invariant] = []
    for function in (sim._check_world, sim._verdict, sim._control):
        source, start = inspect.getsourcelines(function)
        tree = ast.parse(textwrap.dedent("".join(source)))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                line = start + node.lineno - 1
                result.append(Invariant(
                    f"sim.{function.__name__}:{line}", ast.unparse(node.test), (function.__code__, line),
                ))
    assert 0 < len(result) <= MAX_INVARIANTS
    assert len({row.site for row in result}) == len(result)
    return tuple(sorted(result, key=lambda row: row.name))


def _trace_seed(catalog: Sequence[Invariant], action: Callable[[], None]) -> dict[Site, int]:
    counts = {row.site: 0 for row in catalog}
    codes = {code for code, _ in counts}

    def trace(frame: FrameType, event: str, arg: Any) -> Any:
        if event == "call":
            return trace if frame.f_code in codes else None
        if event == "line":
            site = (frame.f_code, frame.f_lineno)
            if site in counts:
                counts[site] += 1
        return trace

    previous = sys.gettrace()
    try:
        sys.settrace(trace)
        action()
    finally:
        sys.settrace(previous)
    return counts


def _seeds(requested: Sequence[int] | None) -> tuple[int, ...]:
    if requested is None:
        return sim._seeds(())
    if not 0 < len(requested) <= sim.MAX_SEEDS or any(type(seed) is not int or seed < 0 for seed in requested):
        raise ValueError(f"expected 1 to {sim.MAX_SEEDS} nonnegative seeds")
    return tuple(dict.fromkeys(requested))


def _selection(task: str | None, control: str | None) -> dict[str, tuple[str, ...]]:
    assert 0 < len(sim.SCENARIOS) <= MAX_SCENARIOS
    if task is not None and task not in sim.SCENARIOS:
        raise ValueError(f"unknown simulation task: {task}")
    if control is not None and control not in CONTROL_NAMES:
        raise ValueError(f"unknown simulation control: {control}")
    selected: dict[str, tuple[str, ...]] = {}
    for name, scenario in sorted(sim.SCENARIOS.items()):
        if task is not None and task != name:
            continue
        controls = sim.NAIVE_CONTROLS if scenario.naive else sim.CONTROLS
        chosen = tuple(value for value in controls if control is None or value == control)
        if chosen:
            selected[name] = chosen
    if not selected:
        raise ValueError("no simulation task supports the selected control")
    return selected


def _run_seed(
    tasks: Path, root: Path, seed: int, selected: dict[str, tuple[str, ...]], failures: list[dict[str, Any]],
) -> None:
    for name, controls in selected.items():
        scenario = sim.SCENARIOS[name]
        for control in controls:
            try:
                world = World(tasks / name, root / name / control, fault_seed=seed)
                sim._control(world, control, scenario, random.Random(f"{seed}|{name}|{control}"))
            except Exception as exc:
                failures.append(sim._failure(seed, name, control, exc))


def _summarize(
    catalog: Sequence[Invariant], by_seed: dict[int, dict[Site, int]],
    selected: dict[str, tuple[str, ...]], failures: list[dict[str, Any]],
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for invariant in catalog:
        hits = {str(seed): counts[invariant.site] for seed, counts in by_seed.items()}
        rows.append({
            "name": invariant.name, "expression": invariant.expression,
            "hits": sum(hits.values()), "hits_by_seed": hits,
            "seeds_hit": sum(count > 0 for count in hits.values()),
        })
    never = [row["name"] for row in rows if row["hits"] == 0]
    return {
        "schema": SCHEMA, "scope": "sim._check_world, sim._verdict, sim._control",
        "seeds": list(by_seed), "tasks": {name: list(controls) for name, controls in selected.items()},
        "invariants": rows, "invariant_count": len(rows), "never_exercised": never,
        "total_hits": sum(row["hits"] for row in rows), "failures": failures,
        "ok": not never and not failures,
    }


def build_report(
    root: Path, seeds: Sequence[int] | None = None, task: str | None = None, control: str | None = None,
) -> dict[str, Any]:
    assert isinstance(root, Path)
    chosen = _seeds(seeds)
    selected = _selection(task, control)
    contents = tuple(content for content in builder.all_contents() if content.name in selected)
    assert {content.name for content in contents} == set(selected)
    catalog = _catalog()
    failures: list[dict[str, Any]] = []
    by_seed: dict[int, dict[Site, int]] = {}
    with tempfile.TemporaryDirectory(prefix="rs-invariant-", dir=root) as raw:
        workspace = Path(raw)
        tasks = workspace / "tasks"
        builder.generate(tasks, contents=contents)
        for seed in chosen:
            target = workspace / f"seed-{seed}"
            by_seed[seed] = _trace_seed(
                catalog, lambda target=target, seed=seed: _run_seed(tasks, target, seed, selected, failures),
            )
    return _summarize(catalog, by_seed, selected, failures)


def format_text(report: dict[str, Any]) -> str:
    lines = [
        "Repo suites invariant census",
        f"scope={report['scope']}",
        f"seeds={report['seeds']} invariants={report['invariant_count']} total_hits={report['total_hits']}",
    ]
    for row in report["invariants"]:
        counts = " ".join(f"{seed}:{count}" for seed, count in row["hits_by_seed"].items())
        lines.append(f"{row['name']} hits={row['hits']} seeds={counts} {row['expression']}")
    lines.append(f"never_exercised={len(report['never_exercised'])}")
    lines.extend(f"  {name}" for name in report["never_exercised"])
    lines.append(f"failures={len(report['failures'])}")
    lines.extend(canon(failure) for failure in report["failures"])
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="rs-census-") as raw:
            report = build_report(Path(raw), args.seed, args.task, args.control)
        rendered = canon(report) + "\n" if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(rendered)
    return int(args.strict and not report["ok"])


class _SimWorld:
    def __init__(self, task_dir: Path, root: Path, *, fault_seed: int) -> None:
        assert task_dir.is_dir()
        self.root = root
        self.seats = ("seat",)
        self.tokens = {"seat": "sample-token"}
        self.fault = random.Random(fault_seed).randrange(2) == 0
        self.active = False
        self._rows = [make_row(GENESIS, 1, 1.0, "world_started", None, {})]
        self._rows.append(make_row(self._rows[0]["entry_hash"], 2, 2.0, "world_closed", None, {"refs": {}}))
        logs = root / "logs/world"
        logs.mkdir(parents=True)
        state = {"closed": True, "rows": self._rows, "head": self._rows[-1]["entry_hash"], "refs": {}}
        (logs / "state.json").write_text(canon(state), encoding="utf-8")
        (logs / "events.jsonl").write_text("\n".join(map(canon, self._rows)), encoding="utf-8")
        (logs / "repo.bundle").touch()

    def start(self) -> None:
        assert not self.active
        self.active = True

    def stop(self) -> None:
        assert self.active
        self.active = False

    def verify(self) -> Verdict:
        assert self.active
        return Verdict(1.0 if self.fault else 0.0, 0, {"failures": ["missing_contribution:seat"]})

    def rows(self) -> list[dict[str, Any]]:
        assert not self.active
        return self._rows


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_counts(root: Path, task: str) -> dict[str, Any]:
    assert random.Random(0).randrange(2) == 1 and random.Random(1).randrange(2) == 0
    clean = build_report(root, (0,), task, "nop")
    assert not clean["failures"] and clean["never_exercised"] and not clean["ok"]
    report = build_report(root, (0, 1, 0), task, "nop")
    assert report["seeds"] == [0, 1] and len(report["failures"]) == 1
    assert report["failures"][0]["seed"] == 1
    assert report["failures"][0]["control"] == "nop"
    assert len(report["invariants"]) == report["invariant_count"]
    assert report["total_hits"] == sum(row["hits"] for row in report["invariants"])
    assert report["never_exercised"] == [row["name"] for row in report["invariants"] if row["hits"] == 0]
    rows = {row["expression"]: row for row in report["invariants"]}
    assert rows['(verdict.reward == 1.0) == (not failures)']["hits_by_seed"] == {"0": 1, "1": 0}
    assert rows["verdict.returncode == 0 and verdict.reward == reward"]["hits_by_seed"] == {"0": 1, "1": 1}
    assert rows["control in REWARDS"]["hits"] == 2
    assert canon(report) == canon(build_report(root, (0, 1), task, "nop"))
    return report


def _dst_cli(root: Path, task: str, report: dict[str, Any]) -> None:
    code, text, errors = _capture(("--help",))
    assert code == 0 and not errors and all(flag in text for flag in ("--seed", "--json", "--strict", "--out"))
    base = ("--task", task, "--control", "nop", "--seed", "0", "--seed", "1")
    target = root / "nested" / "census.json"
    code, text, errors = _capture((*base, "--json", "--strict", "--out", str(target)))
    assert code == 1 and not errors and json.loads(text) == report
    assert target.read_text(encoding="utf-8") == text == canon(report) + "\n"
    code, text, errors = _capture(base)
    assert code == 0 and not errors and text == format_text(report)
    code, _, errors = _capture(("--seed", "-1"))
    assert code == 2 and "nonnegative" in errors
    code, _, errors = _capture(("--task", "invalid"))
    assert code == 2 and errors
    code, text, errors = _capture((*base[:-2], "--strict", "--json"))
    clean = json.loads(text)
    assert code == 1 and not errors and not clean["failures"] and clean["never_exercised"]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    task = next(iter(sim.SCENARIOS))
    previous = sys.gettrace()
    with patch.object(sys.modules[__name__], "World", _SimWorld):
        report = _dst_counts(root, task)
        _dst_cli(root, task, report)
    assert sys.gettrace() is previous


if __name__ == "__main__":
    raise SystemExit(main())
