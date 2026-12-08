from __future__ import annotations

import argparse
import dataclasses
import io
import json
import math
import random
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import builder, rt_verify, spec
from .rt_common import canon, path_owned

SCHEMA = 2
DEFAULT_SEED = 0
DEFAULT_MUTATIONS = 8
MAX_MUTATIONS = 64
MAX_SUITES = 128
CheckRunner = Callable[[Mapping[str, Any], Path, Path], bool]
CheckResults = dict[str, bool | None]


def _mutation_limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an integer mutation count") from exc
    if not 1 <= value <= MAX_MUTATIONS:
        raise argparse.ArgumentTypeError(f"mutation count must be in 1..{MAX_MUTATIONS}")
    return value


def _rate(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a kill rate in 0..1") from exc
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("expected a kill rate in 0..1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.mutation_probe",
        description=("Validate suites: the gold tree passes, the seed tree and every single-seat gold tree fail, "
                     "and seeded single-file reference rollbacks are rejected."),
    )
    parser.add_argument("--task", help="probe only this suite name")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--mutations", type=_mutation_limit, default=DEFAULT_MUTATIONS,
                        help="maximum distinct file rollbacks per suite")
    parser.add_argument("--min-kill-rate", type=_rate, default=1.0,
                        help="minimum measured kill rate per suite, in 0..1")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on incomplete or below-target probes")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _reference(content: spec.TaskContent) -> tuple[dict[str, str], tuple[str, ...]]:
    content.validate()
    files = dict(content.seed_files)
    candidates = []
    for seat in sorted(content.gold_files):
        for path, text in sorted(content.gold_files[seat].items()):
            assert not path_owned(path, content.protected_prefixes)
            if files.get(path) != text:
                candidates.append(path)
            files[path] = text
    assert len(candidates) == len(set(candidates)) <= spec.MAX_FILES * len(content.seats)
    files.update(content.hidden_files)
    assert len(files) <= spec.MAX_FILES * (2 + len(content.seats))
    return files, tuple(sorted(candidates))


def _sample(candidates: Sequence[str], task: str, seed: int, limit: int) -> tuple[str, ...]:
    assert len(candidates) <= spec.MAX_FILES * 8 and 1 <= limit <= MAX_MUTATIONS
    rng = random.Random(f"{seed}:{task}")
    return tuple(sorted(rng.sample(candidates, min(limit, len(candidates)))))


def _materialize(
    work: Path, reference: Mapping[str, str], seed_files: Mapping[str, str], mutation: str | None,
) -> None:
    assert mutation is None or mutation in reference
    assert len(reference) <= spec.MAX_FILES * 10
    work.mkdir()
    for path, text in sorted(reference.items()):
        if path == mutation:
            if path not in seed_files:
                continue
            text = seed_files[path]
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        target.chmod(0o755 if path.endswith(".sh") else 0o644)


def _gate_failures(content: spec.TaskContent, work: Path) -> frozenset[str] | None:
    config = spec.verify_config(content, "team")
    with tempfile.TemporaryDirectory(prefix="gates-", dir=work.parent) as raw:
        (Path(raw) / "gates.py").write_text(content.gates_py, encoding="utf-8")
        context = {"rows": [], "config": dict(config), "expect": config["expect"], "mode": "team",
                   "seats": config["seats"], "seat_roles": config["seat_roles"], "base": "", "tip": "",
                   "pushes": [], "tree_dir": str(work), "read": lambda path: rt_verify._read_work(work, path),
                   "closed": {}}
        details = rt_verify._blank_details(config)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            rt_verify._run_gates(Path(raw), context, details)
    return None if details["error"] else frozenset(details["gates"])


def _evaluate(
    root: Path, content: spec.TaskContent, reference: Mapping[str, str], mutation: str | None,
    runner: CheckRunner, gate_base: frozenset[str] | None = None,
) -> CheckResults:
    checks = spec.verify_config(content, "team")["checks"]
    assert 0 < len(checks) <= 16
    results: CheckResults = {}
    with tempfile.TemporaryDirectory(prefix="candidate-", dir=root) as raw:
        workspace = Path(raw)
        work, home = workspace / "work", workspace / "home"
        _materialize(work, reference, content.seed_files, mutation)
        home.mkdir()
        for check in checks:
            try:
                result = runner(check, work, home)
            except OSError:
                results[check["name"]] = None
            else:
                assert type(result) is bool
                results[check["name"]] = result
        found = _gate_failures(content, work) if gate_base is not None else None
        if found is not None and gate_base is not None:
            results["gates"] = not found - gate_base
    assert len(results) in (len(checks), len(checks) + 1)
    return results


def _baseline_gates(root: Path, content: spec.TaskContent, reference: Mapping[str, str]) -> frozenset[str] | None:
    with tempfile.TemporaryDirectory(prefix="baseline-", dir=root) as raw:
        work = Path(raw) / "work"
        _materialize(work, reference, content.seed_files, None)
        return _gate_failures(content, work)


def _tree(content: spec.TaskContent, layers: Sequence[Mapping[str, str]]) -> dict[str, str]:
    assert len(layers) <= 2 * len(content.seats) + 1
    files = dict(content.seed_files)
    for layer in layers:
        files.update(layer)
    files.update(content.hidden_files)
    return files


def _plan(content: spec.TaskContent) -> list[tuple[str, tuple[Mapping[str, str], ...], bool]]:
    gold, alt = content.gold_files, content.alt_gold_files
    plan: list[tuple[str, tuple[Mapping[str, str], ...], bool]] = [("seed", (), False)]
    if len(gold) >= 2:
        plan.extend((f"seat-only:{seat}", (gold[seat],), False) for seat in sorted(gold))
    if alt:
        plan.append(("alt", tuple(alt[seat] for seat in sorted(alt)), True))
        for seat in sorted(alt):
            others = tuple(alt[other] for other in sorted(alt) if other != seat)
            plan.append((f"cross:{seat}", (*others, gold[seat]), False))
    full = tuple(gold[seat] for seat in sorted(gold))
    plan.extend((f"hack:{name}", (*full, files), False) for name, files in sorted(content.hack_files.items()))
    assert len(plan) <= 2 + 2 * len(content.seats) + len(content.hack_files)
    return plan


def _controls(root: Path, content: spec.TaskContent, runner: CheckRunner) -> list[dict[str, Any]]:
    rows = []
    for name, layers, expected in _plan(content):
        results = _evaluate(root, content, _tree(content, layers), None, runner)
        status = _status(results)
        accepted = None if status == "unmeasured" else status == "survived"
        rows.append({"control": name, "checks": results, "accepted": accepted, "expected": expected,
                     "ok": accepted is expected})
    return rows


def _status(results: CheckResults) -> str:
    assert results
    if None in results.values():
        return "unmeasured"
    return "survived" if all(results.values()) else "killed"


def _counts(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    killed = sum(row["status"] == "killed" for row in rows)
    survived = sum(row["status"] == "survived" for row in rows)
    unmeasured = sum(row["status"] == "unmeasured" for row in rows)
    measured = killed + survived
    assert measured + unmeasured == len(rows)
    return {
        "mutations": len(rows), "killed": killed, "survived": survived,
        "unmeasured": unmeasured, "kill_rate": killed / measured if measured else None,
    }


def _probe_suite(
    root: Path, content: spec.TaskContent, seed: int, limit: int, target: float, runner: CheckRunner,
) -> dict[str, Any]:
    reference, candidates = _reference(content)
    selected = _sample(candidates, content.name, seed, limit)
    baseline = _evaluate(root, content, reference, None, runner)
    baseline_ok = all(baseline.values())
    gate_base = _baseline_gates(root, content, reference) if baseline_ok else None
    rows = []
    for path in selected:
        results = _evaluate(root, content, reference, path, runner, gate_base) if baseline_ok else {}
        rows.append({
            "path": path,
            "operator": "revert-to-seed" if path in content.seed_files else "remove-added-file",
            "checks": results,
            "status": _status(results) if baseline_ok else "unmeasured",
        })
    counts = _counts(rows)
    rate = counts["kill_rate"]
    controls = _controls(root, content, runner)
    controls_ok = all(row["ok"] for row in controls)
    return {
        "task": content.name, "eligible_files": len(candidates), "baseline": baseline,
        "baseline_ok": baseline_ok, "controls": controls, "controls_ok": controls_ok, **counts, "results": rows,
        "ok": baseline_ok and controls_ok and counts["unmeasured"] == 0 and rate is not None and rate >= target,
    }


def build_report(
    contents: Sequence[spec.TaskContent], seed: int = DEFAULT_SEED, mutations: int = DEFAULT_MUTATIONS,
    min_kill_rate: float = 1.0, task: str | None = None, *, root: Path | None = None,
    runner: CheckRunner = rt_verify._run_check,
) -> dict[str, Any]:
    assert 0 < len(contents) <= MAX_SUITES and type(seed) is int
    assert type(mutations) is int and 1 <= mutations <= MAX_MUTATIONS
    assert math.isfinite(min_kill_rate) and 0 <= min_kill_rate <= 1
    assert len({content.name for content in contents}) == len(contents)
    selected = sorted((content for content in contents if task is None or content.name == task),
                      key=lambda content: content.name)
    if not selected:
        raise ValueError(f"unknown task: {task}")
    with tempfile.TemporaryDirectory(prefix="rs-mutation-probe-", dir=root) as raw:
        suites = [_probe_suite(Path(raw), content, seed, mutations, min_kill_rate, runner)
                  for content in selected]
    return {
        "schema": SCHEMA, "method": "seeded-single-file-reference-rollback",
        "scope": "verifier checks, plus team-mode gates on the tree for rollbacks; rejection includes verifier timeouts; no equivalence proof",
        "controls": "seed, single-seat gold, cross-mixed reference and hack trees must be rejected; the alt reference must pass",
        "seed": seed, "max_mutations_per_suite": mutations, "min_kill_rate": min_kill_rate,
        "suites_checked": len(suites), "ok": all(row["ok"] for row in suites),
        "controls_failed": sum(not control["ok"] for row in suites for control in row["controls"]),
        **_counts([mutation for suite in suites for mutation in suite["results"]]),
        "suites": suites,
    }


def _format_rate(rate: float | None) -> str:
    return "unmeasured" if rate is None else f"{rate:.1%}"


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites mutation probe", f"seed={report['seed']} {report['scope']}"]
    for row in report["suites"]:
        lines.append(
            f"{'PASS' if row['ok'] else 'FAIL'} {row['task']} baseline_ok={row['baseline_ok']} "
            f"sample={row['mutations']}/{row['eligible_files']} killed={row['killed']} "
            f"survived={row['survived']} unmeasured={row['unmeasured']} "
            f"kill_rate={_format_rate(row['kill_rate'])}"
        )
        for control in row["controls"]:
            verdict = {True: "accepted", False: "rejected", None: "unmeasured"}[control["accepted"]]
            want = "accepted" if control["expected"] else "rejected"
            lines.append(f"  control {control['control']}: {verdict}{'' if control['ok'] else f' (must be {want})'}")
        for result in row["results"]:
            lines.append(f"  {result['status']}: {result['operator']} {result['path']}")
    lines.append(
        f"ok={report['ok']} killed={report['killed']} survived={report['survived']} "
        f"unmeasured={report['unmeasured']} kill_rate={_format_rate(report['kill_rate'])} "
        f"controls_failed={report['controls_failed']}"
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(builder.all_contents(), args.seed, args.mutations, args.min_kill_rate, args.task)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(rendered)
    return int(args.strict and not report["ok"])


def _fixture() -> spec.TaskContent:
    return spec.TaskContent(
        name="probe-example", title="Mutation probe example", seats=("left", "right"), modes=("team",),
        seed_files={"value.txt": "0\n", "README.txt": "seed\n", "unchanged.txt": "same\n"},
        role_paths={"left": ("value.txt", "unchanged.txt"), "right": ("README.txt", "added.txt")},
        gold_files={"left": {"value.txt": "1\n", "unchanged.txt": "same\n"},
                    "right": {"README.txt": "reference\n", "added.txt": "present\n"}},
        hidden_files={"checks/verify.py": (
            "from pathlib import Path\n"
            "assert Path('value.txt').read_text() == '1\\n'\n"
            "assert Path('added.txt').read_text() == 'present\\n'\n"
        )},
        protected_prefixes=("checks/",), checks=(spec.Check("value", ("python3", "checks/verify.py"), 2.0),),
        instructions={"left": "Update value.", "right": "Update README."},
        contribution={"left": ("update",), "right": ("update",)},
        gates_py="def check(context):\n    return []\n", solve_py="pass\n",
    )


def _dst_real(root: Path, content: spec.TaskContent) -> None:
    reference, candidates = _reference(content)
    assert candidates == ("README.txt", "added.txt", "value.txt")
    report = build_report((content,), seed=42, root=root)
    assert not report["ok"] and report["kill_rate"] == 2 / 3
    assert report["mutations"] == 3 and report["killed"] == 2 and report["survived"] == 1
    row = report["suites"][0]
    assert row["baseline"] == {"value": True} and row["controls_ok"] and report["controls_failed"] == 0
    assert [control["control"] for control in row["controls"]] == ["seed", "seat-only:left", "seat-only:right"]
    assert all(control["accepted"] is False for control in row["controls"])
    lonely = dataclasses.replace(content, hidden_files={"checks/verify.py": (
        "from pathlib import Path\nassert Path('value.txt').read_text() == '1\\n'\n")})
    _dst_references(root, content)
    lone = build_report((lonely,), seed=42, root=root, min_kill_rate=0)
    assert not lone["ok"] and lone["controls_failed"] == 1
    assert [control["accepted"] for control in lone["suites"][0]["controls"]] == [False, True, False]
    assert {result["path"]: result["status"] for result in row["results"]} == {
        "value.txt": "killed", "added.txt": "killed", "README.txt": "survived",
    }
    assert _reference(content) == (reference, candidates)
    gated = dataclasses.replace(content, gates_py=(
        "def check(context):\n    return [] if context['read']('README.txt') == 'reference\\n' else ['readme_stale']\n"))
    gate_row = build_report((gated,), seed=42, root=root)["suites"][0]
    assert gate_row["ok"] and {result["path"]: result["checks"].get("gates") for result in gate_row["results"]} == {
        "value.txt": True, "added.txt": True, "README.txt": False}, gate_row["results"]
    assert canon(report) == canon(build_report((content,), seed=42, root=root))
    selected = _sample(candidates, content.name, 42, 1)
    assert len(selected) == 1 and selected[0] in candidates
    assert selected == _sample(candidates, content.name, 42, 1)
    assert len({_sample(candidates, content.name, seed, 1) for seed in range(8)}) > 1


def _dst_references(root: Path, content: spec.TaskContent) -> None:
    alt = {"left": {"value.txt": "1\n", "unchanged.txt": "alt\n"},
           "right": {"README.txt": "alt\n", "added.txt": "present\n"}}
    hacks = {"absent": {"added.txt": "absent\n"}, "inert": {"README.txt": "inert\n"}}
    probed = dataclasses.replace(content, alt_gold_files=alt, hack_files=hacks)
    probed.validate()
    row = build_report((probed,), seed=42, root=root, min_kill_rate=0)["suites"][0]
    verdicts = {control["control"]: (control["accepted"], control["ok"]) for control in row["controls"]}
    assert verdicts == {
        "seed": (False, True), "seat-only:left": (False, True), "seat-only:right": (False, True),
        "alt": (True, True), "cross:left": (True, False), "cross:right": (True, False),
        "hack:absent": (False, True), "hack:inert": (True, False),
    }, verdicts
    assert not row["controls_ok"] and not row["ok"]


def _dst_faults(root: Path, content: spec.TaskContent) -> None:
    def reject_baseline(check: Mapping[str, Any], work: Path, home: Path) -> bool:
        assert (work / "value.txt").read_text() in ("0\n", "1\n")
        assert home.is_dir() and check["name"] == "value"
        return False

    report = build_report((content,), root=root, runner=reject_baseline)
    assert not report["ok"] and report["kill_rate"] is None and report["unmeasured"] == 3
    assert report["killed"] == report["survived"] == 0
    assert not report["suites"][0]["baseline_ok"] and report["suites"][0]["controls_ok"]

    def fault(check: Mapping[str, Any], work: Path, home: Path) -> bool:
        assert not (work / "scratch").exists()
        (work / "scratch").touch()
        if (work / "value.txt").read_text() == "0\n":
            raise OSError("injected check launch failure")
        return rt_verify._run_check(check, work, home)

    report = build_report((content,), root=root, runner=fault, min_kill_rate=0)
    assert not report["ok"] and report["kill_rate"] == 0.5
    assert report["unmeasured"] == report["killed"] == report["survived"] == 1
    assert report["suites"][0]["baseline_ok"] and report["controls_failed"] == 2
    assert report["suites"][0]["controls"][0] == {
        "control": "seed", "checks": {"value": None}, "accepted": None, "expected": False, "ok": False}
    assert not tuple(root.iterdir())


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, content: spec.TaskContent) -> None:
    with patch.object(builder, "all_contents", return_value=(content,)):
        code, output, errors = _capture(("--help",))
        assert code == 0 and "--mutations" in output and not errors
        for args in (("--task", "unknown"), ("--mutations", "0"), ("--mutations", "65"),
                     ("--min-kill-rate", "nan"), ("--min-kill-rate", "1.01"), ("--seed", "bad")):
            code, output, errors = _capture(args)
            assert code == 2 and not output and "error:" in errors
        flags = ("--task", content.name, "--seed", "42", "--mutations", "3", "--json")
        target = root / "reports" / "mutations.json"
        code, output, errors = _capture((*flags, "--strict", "--out", str(target)))
        report = json.loads(output)
        assert code == 1 and not errors and report["seed"] == 42 and report["survived"] == 1
        assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
        code, output, errors = _capture(flags)
        assert code == 0 and not errors and json.loads(output) == report
        code, output, errors = _capture((*flags, "--strict", "--min-kill-rate", "0.5"))
        assert code == 0 and not errors and json.loads(output)["ok"]
        code, output, errors = _capture(("--task", content.name, "--mutations", "1"))
        assert code == 0 and not errors and "sample=1/3" in output


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    content = _fixture()
    with tempfile.TemporaryDirectory(prefix="dst-mutation-", dir=root) as raw:
        workspace = Path(raw)
        _dst_real(workspace, content)
        _dst_faults(workspace, content)
        _dst_cli(workspace, content)


if __name__ == "__main__":
    raise SystemExit(main())
