from __future__ import annotations

import argparse
import hashlib
import io
import itertools
import json
import os
import random
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from . import builder, mutation_probe, rt_verify, spec
from .rt_common import canon, sha256_text

SCHEMA = 1
DEFAULT_REPEATS = 1
MAX_REPEATS = 8
MAX_SUITES = 128
MAX_CHECKS = 16
MAX_SNAPSHOT_ENTRIES = 20_000
MAX_RESIDUE = 16
STATUSES = ("independent", "coupled", "fails-alone", "unstable", "unmeasured")
SCOPE = (
    "reference tree only; pairwise coupling through the work tree and HOME; "
    "state outside both is not reset; no chains of three or more checks"
)
CheckRunner = Callable[[Mapping[str, Any], Path, Path], bool]
Outcome = bool | None
Snapshot = dict[str, str]
Residue = set[tuple[str, str]]


def _repeat_count(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected an integer repeat count") from exc
    if not 1 <= value <= MAX_REPEATS:
        raise argparse.ArgumentTypeError(f"repeat count must be in 1..{MAX_REPEATS}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_order_coupling",
        description="Detect verifier checks that pass alone but fail after another check.",
        epilog="Runs both orders of every check pair on the reference tree, each order from "
        "an identical clean work tree and HOME. " + SCOPE + ".",
    )
    parser.add_argument("--task", help="probe only this suite name")
    parser.add_argument("--repeats", type=_repeat_count, default=DEFAULT_REPEATS,
                        help="clean-fixture runs per pair order; mixed results report as unstable")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 unless every pair order is independent")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _signature(path: Path) -> str:
    try:
        if path.is_symlink():
            return "link:" + os.readlink(path)
        if path.is_dir():
            return "dir"
        if not path.is_file():
            return "special"
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return f"file:{'x' if path.stat().st_mode & 0o111 else '-'}:{digest}"
    except OSError:
        return "unreadable"


def _snapshot(workspace: Path) -> Snapshot:
    entries: Snapshot = {}
    for base, dirs, files in os.walk(workspace):
        for name in (*dirs, *files):
            path = Path(base, name)
            entries[path.relative_to(workspace).as_posix()] = _signature(path)
            if len(entries) > MAX_SNAPSHOT_ENTRIES:
                raise ValueError(f"fixture snapshot exceeds {MAX_SNAPSHOT_ENTRIES} entries")
    return entries


def _residue(clean: Snapshot, dirty: Snapshot) -> Residue:
    return {
        (path, "added" if path not in clean else "removed" if path not in dirty else "changed")
        for path in clean.keys() | dirty.keys()
        if clean.get(path) != dirty.get(path)
    }


def _clean_fixture(workspace: Path, content: spec.TaskContent, reference: Mapping[str, str]) -> Snapshot:
    mutation_probe._materialize(workspace / "work", reference, content.seed_files, None)
    (workspace / "home").mkdir()
    return _snapshot(workspace)


def _measure(runner: CheckRunner, check: Mapping[str, Any], workspace: Path) -> Outcome:
    try:
        result = runner(check, workspace / "work", workspace / "home")
    except OSError:
        return None
    assert type(result) is bool
    return result


def _run_order(
    root: Path, content: spec.TaskContent, reference: Mapping[str, str], expected: Snapshot,
    order: tuple[Mapping[str, Any], Mapping[str, Any]], runner: CheckRunner,
) -> tuple[Outcome, Outcome, Residue]:
    first, second = order
    assert first["name"] != second["name"]
    with tempfile.TemporaryDirectory(prefix="order-", dir=root) as raw:
        workspace = Path(raw)
        clean = _clean_fixture(workspace, content, reference)
        assert clean == expected, "clean fixtures differ"
        alone = _measure(runner, first, workspace)
        residue = _residue(clean, _snapshot(workspace))
        after = None if alone is None else _measure(runner, second, workspace)
    return alone, after, residue


def _verdict(results: Sequence[Outcome]) -> str:
    if not results:
        return "unpaired"
    if None in results:
        return "unmeasured"
    if all(results):
        return "pass"
    return "unstable" if any(results) else "fail"


def _status(alone: str, after: str) -> str:
    assert "unpaired" not in (alone, after)
    if "unmeasured" in (alone, after):
        return "unmeasured"
    if "unstable" in (alone, after):
        return "unstable"
    if alone == "fail":
        return "fails-alone"
    return "coupled" if after == "fail" else "independent"


def _counts(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts = {status.replace("-", "_"): sum(row["status"] == status for row in rows)
              for status in STATUSES}
    assert sum(counts.values()) == len(rows)
    return {"orders": len(rows), **counts}


def _order_rows(
    alone: Mapping[str, Sequence[Outcome]], after: Mapping[tuple[str, str], Sequence[Outcome]],
    residue: Mapping[tuple[str, str], Residue],
) -> list[dict[str, Any]]:
    rows = []
    for before, check in sorted(after):
        changes = sorted(residue[(before, check)])
        verdicts = _verdict(alone[check]), _verdict(after[(before, check)])
        rows.append({
            "before": before, "check": check, "alone": verdicts[0], "after": verdicts[1],
            "status": _status(*verdicts), "residue_count": len(changes),
            "residue": [{"path": path, "change": change} for path, change in changes[:MAX_RESIDUE]],
        })
    return rows


def _probe_suite(
    root: Path, content: spec.TaskContent, repeats: int, runner: CheckRunner,
) -> dict[str, Any]:
    reference, _ = mutation_probe._reference(content)
    checks = {check["name"]: check for check in spec.verify_config(content, "team")["checks"]}
    assert 0 < len(checks) == len(content.checks) <= MAX_CHECKS
    with tempfile.TemporaryDirectory(prefix="clean-", dir=root) as raw:
        expected = _clean_fixture(Path(raw), content, reference)
    alone: dict[str, list[Outcome]] = {name: [] for name in sorted(checks)}
    after: dict[tuple[str, str], list[Outcome]] = {}
    residue: dict[tuple[str, str], Residue] = {}
    for left, right in itertools.combinations(alone, 2):
        for first, second in ((left, right), (right, left)):
            for _ in range(repeats):
                order = checks[first], checks[second]
                results = _run_order(root, content, reference, expected, order, runner)
                alone[first].append(results[0])
                after.setdefault((first, second), []).append(results[1])
                residue.setdefault((first, second), set()).update(results[2])
    rows = _order_rows(alone, after, residue)
    counts = _counts(rows)
    assert counts["orders"] == len(checks) * (len(checks) - 1)
    return {
        "task": content.name, "fixture_sha256": sha256_text(canon(expected)),
        "fixture_entries": len(expected),
        "checks": {name: _verdict(results) for name, results in alone.items()},
        **counts, "ok": counts["independent"] == counts["orders"], "results": rows,
    }


def build_report(
    contents: Sequence[spec.TaskContent], repeats: int = DEFAULT_REPEATS, task: str | None = None,
    *, root: Path | None = None, runner: CheckRunner = rt_verify._run_check,
) -> dict[str, Any]:
    assert 0 < len(contents) <= MAX_SUITES
    assert type(repeats) is int and 1 <= repeats <= MAX_REPEATS
    assert len({content.name for content in contents}) == len(contents)
    selected = sorted((content for content in contents if task is None or content.name == task),
                      key=lambda content: content.name)
    if not selected:
        raise ValueError(f"unknown task: {task}")
    with tempfile.TemporaryDirectory(prefix="rs-order-coupling-", dir=root) as raw:
        suites = [_probe_suite(Path(raw), content, repeats, runner) for content in selected]
    return {
        "schema": SCHEMA, "method": "both-pair-orders-from-identical-clean-fixtures",
        "scope": SCOPE, "repeats": repeats, "suites_checked": len(suites),
        "ok": all(row["ok"] for row in suites),
        **_counts([order for suite in suites for order in suite["results"]]),
        "suites": suites,
    }


def _tally(row: Mapping[str, Any]) -> str:
    return " ".join(f"{key}={row[key]}" for key in (
        "orders", "independent", "coupled", "fails_alone", "unstable", "unmeasured",
    ))


def _finding(row: Mapping[str, Any]) -> str:
    listed = ", ".join(f"{item['change']} {item['path']}" for item in row["residue"]) or "none"
    hidden = row["residue_count"] - len(row["residue"])
    return (
        f"  {row['status']}: {row['check']} alone={row['alone']} after {row['before']}={row['after']}; "
        f"residue of {row['before']}: {listed}{f' (+{hidden} more)' if hidden else ''}"
    )


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites verifier order coupling", f"repeats={report['repeats']} {report['scope']}"]
    for suite in report["suites"]:
        lines.append(
            f"{'PASS' if suite['ok'] else 'FAIL'} {suite['task']} checks={len(suite['checks'])} "
            f"{_tally(suite)} fixture={suite['fixture_sha256'][:12]}"
        )
        lines.extend(_finding(row) for row in suite["results"] if row["status"] != "independent")
    lines.append(f"ok={report['ok']} suites_checked={report['suites_checked']} {_tally(report)}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(builder.all_contents(), args.repeats, args.task,
                              runner=rt_verify._run_check)
        rendered = canon(report) if args.json else format_text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(rendered)
    return int(args.strict and not report["ok"])


_DST_HEAD = "from pathlib import Path\nassert Path('value.txt').read_text() == '1\\n'\n"
_DST_SCRIPTS = {
    "stamp": "Path('build').mkdir()\nPath('build/stamp.txt').write_text('built\\n')\n",
    "fresh": "assert not Path('build').exists()\n",
    "cache": "(Path.home() / 'cache.json').write_text('{}\\n')\n",
}
_DST_BUILD = [{"path": "work/build", "change": "added"},
              {"path": "work/build/stamp.txt", "change": "added"}]
DST_SEEDS = (0, 7, 2026)


def _fixture(names: Sequence[str], name: str = "order-example") -> spec.TaskContent:
    assert names and set(names) <= set(_DST_SCRIPTS)
    return spec.TaskContent(
        name=name, title="Order coupling example", seats=("left", "right"), modes=("team",),
        seed_files={"value.txt": "0\n", "README.txt": "seed\n"},
        role_paths={"left": ("value.txt",), "right": ("README.txt",)},
        gold_files={"left": {"value.txt": "1\n"}, "right": {"README.txt": "reference\n"}},
        hidden_files={f"checks/{check}.py": _DST_HEAD + _DST_SCRIPTS[check] for check in names},
        protected_prefixes=("checks/",),
        checks=tuple(spec.Check(check, ("python3", f"checks/{check}.py"), 5.0) for check in names),
        instructions={"left": "Update value.", "right": "Update README."},
        contribution={"left": ("update",), "right": ("update",)},
        gates_py="def check(context):\n    return []\n", solve_py="pass\n",
    )


def _sim(
    calls: list[tuple[str, bool]], rng: random.Random | None = None, flaky: str = "",
    failing: str = "", broken: tuple[str, bool] | None = None,
) -> CheckRunner:
    def run(check: Mapping[str, Any], work: Path, home: Path) -> bool:
        name = check["name"]
        build, cache = work / "build", home / "cache.json"
        dirty = build.exists() or cache.exists()
        if (name, dirty) == broken:
            raise OSError("injected check launch failure")
        calls.append((name, dirty))
        passed = (work / "value.txt").read_text(encoding="utf-8") == "1\n" and name != failing
        if name == "stamp" and passed:
            passed = not build.exists()
            if passed:
                build.mkdir()
                (build / "stamp.txt").write_text("built\n", encoding="utf-8")
        elif name == "fresh":
            passed = passed and not build.exists()
        elif name == "cache" and passed:
            cache.write_text("{}\n", encoding="utf-8")
        if name == flaky and rng is not None:
            passed = passed and rng.random() < 0.5
        return passed
    return run


def _by_order(report: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    assert len(report["suites"]) == 1
    return {(row["before"], row["check"]): row for row in report["suites"][0]["results"]}


def _dst_real(root: Path) -> None:
    content = _fixture(("stamp", "fresh"))
    report = build_report((content,), root=root)
    rows = _by_order(report)
    assert not report["ok"] and report["orders"] == 2
    assert report["coupled"] == report["independent"] == 1
    assert rows[("stamp", "fresh")] == {
        "before": "stamp", "check": "fresh", "alone": "pass", "after": "fail",
        "status": "coupled", "residue_count": 2, "residue": _DST_BUILD,
    }
    assert rows[("fresh", "stamp")]["status"] == "independent"
    assert rows[("fresh", "stamp")]["residue"] == []
    assert report["suites"][0]["checks"] == {"fresh": "pass", "stamp": "pass"}
    calls: list[tuple[str, bool]] = []
    assert canon(report) == canon(build_report((content,), root=root, runner=_sim(calls)))
    assert calls == [("fresh", False), ("stamp", False), ("stamp", False), ("fresh", True)]
    assert not tuple(root.iterdir())


def _dst_matrix(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    names = ["stamp", "fresh", "cache"]
    calls: list[tuple[str, bool]] = []
    report = build_report((_fixture(names),), root=root, runner=_sim(calls))
    rows = _by_order(report)
    assert len(rows) == report["orders"] == 6 and len(calls) == 12
    assert sum(not dirty for _, dirty in calls) == 8
    assert report["coupled"] == 1 and report["independent"] == 5 and not report["ok"]
    assert {order for order, row in rows.items() if row["status"] == "coupled"} == {("stamp", "fresh")}
    assert rows[("stamp", "fresh")]["residue"] == rows[("stamp", "cache")]["residue"] == _DST_BUILD
    assert rows[("cache", "fresh")]["residue"] == [{"path": "home/cache.json", "change": "added"}]
    assert rows[("fresh", "cache")]["residue_count"] == 0
    rng.shuffle(names)
    repeats = rng.randint(2, 3)
    calls.clear()
    repeated = build_report((_fixture(names),), repeats, root=root, runner=_sim(calls))
    assert len(calls) == 12 * repeats and repeated["repeats"] == repeats
    assert canon({**repeated, "repeats": 1}) == canon(report)
    clean = (_fixture(("fresh", "cache"), "order-clean"), _fixture(("stamp",), "order-single"))
    report = build_report(rng.sample(clean, 2), root=root, runner=_sim(calls))
    assert report["ok"] and report["orders"] == report["independent"] == 2
    assert [suite["task"] for suite in report["suites"]] == ["order-clean", "order-single"]
    single = report["suites"][1]
    assert single["ok"] and single["orders"] == 0 and single["checks"] == {"stamp": "unpaired"}
    assert single["fixture_sha256"] != report["suites"][0]["fixture_sha256"]
    assert not tuple(root.iterdir())


def _dst_faults(root: Path, seed: int) -> None:
    content = _fixture(("stamp", "fresh", "cache"))
    calls: list[tuple[str, bool]] = []
    report = build_report((content,), root=root, runner=_sim(calls, broken=("fresh", True)))
    rows = _by_order(report)
    assert not report["ok"] and report["unmeasured"] == 2 and report["coupled"] == 0
    assert rows[("stamp", "fresh")]["after"] == rows[("cache", "fresh")]["after"] == "unmeasured"
    assert rows[("stamp", "fresh")]["alone"] == "pass" and len(calls) == 10
    calls.clear()
    report = build_report((content,), root=root, runner=_sim(calls, broken=("stamp", False)))
    rows = _by_order(report)
    assert report["unmeasured"] == 4 and report["independent"] == 2 and len(calls) == 7
    assert rows[("stamp", "cache")]["residue_count"] == 0
    assert report["suites"][0]["checks"]["stamp"] == "unmeasured"
    report = build_report((content,), root=root, runner=_sim(calls, failing="cache"))
    rows = _by_order(report)
    assert report["fails_alone"] == 2 and report["coupled"] == 1 and report["independent"] == 3
    assert rows[("fresh", "cache")]["status"] == rows[("stamp", "cache")]["status"] == "fails-alone"
    flaky = [canon(build_report((content,), 3, root=root,
                                runner=_sim(calls, random.Random(seed), flaky="fresh")))
             for _ in range(2)]
    report = json.loads(flaky[0])
    rows = _by_order(report)
    assert flaky[0] == flaky[1] and report["unstable"] == 2 and report["coupled"] == 0
    assert rows[("stamp", "fresh")]["status"] == rows[("cache", "fresh")]["status"] == "unstable"
    assert report["suites"][0]["checks"]["fresh"] == "unstable"
    assert not tuple(root.iterdir())


def _dst_drift(root: Path, seed: int) -> None:
    content = _fixture(("stamp", "fresh", "cache"))
    materialize = mutation_probe._materialize
    target = random.Random(seed).randint(2, 7)
    count = [0]

    def drift(work: Path, *args: Any) -> None:
        materialize(work, *args)
        count[0] += 1
        if count[0] == target:
            (work / "stray.txt").write_text("drift\n", encoding="utf-8")

    with patch.object(mutation_probe, "_materialize", side_effect=drift):
        try:
            build_report((content,), root=root, runner=_sim([]))
        except AssertionError as exc:
            assert str(exc) == "clean fixtures differ" and count[0] == target
        else:
            raise AssertionError("fixture drift accepted")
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


def _dst_cli(root: Path) -> None:
    contents = (_fixture(("stamp", "fresh", "cache")), _fixture(("fresh", "cache"), "order-clean"))
    with (patch.object(builder, "all_contents", return_value=contents),
          patch.object(rt_verify, "_run_check", _sim([]))):
        code, output, errors = _capture(("--help",))
        assert code == 0 and "--repeats" in output and "--strict" in output and not errors
        for args in (("--task", "unknown"), ("--repeats", "0"), ("--repeats", "bad"),
                     ("--repeats", str(MAX_REPEATS + 1)), ("--out",)):
            code, output, errors = _capture(args)
            assert code == 2 and not output and "error:" in errors
        flags = ("--task", "order-example", "--json")
        target = root / "reports" / "coupling.json"
        code, output, errors = _capture((*flags, "--strict", "--repeats", "2", "--out", str(target)))
        report = json.loads(output)
        assert code == 1 and not errors and report["repeats"] == 2 and report["coupled"] == 1
        assert output == canon(report) + "\n" == target.read_text(encoding="utf-8")
        code, output, errors = _capture(flags)
        assert code == 0 and not errors and json.loads(output) == {**report, "repeats": 1}
        code, output, errors = _capture(("--task", "order-clean", "--strict"))
        assert code == 0 and not errors and "PASS order-clean checks=2 orders=2" in output
        code, output, errors = _capture(("--strict",))
        assert code == 1 and not errors and "ok=False suites_checked=2 orders=8" in output
        assert ("  coupled: fresh alone=pass after stamp=fail; residue of stamp: "
                "added work/build, added work/build/stamp.txt\n") in output
        with patch(f"{__name__}.MAX_RESIDUE", 1):
            code, output, errors = _capture(())
        assert code == 0 and "residue of stamp: added work/build (+1 more)\n" in output
        with patch(f"{__name__}.MAX_SNAPSHOT_ENTRIES", 3):
            code, output, errors = _capture(("--json",))
        assert code == 2 and not output and "fixture snapshot exceeds 3 entries" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dst-order-coupling-", dir=root) as raw:
        workspace = Path(raw)
        _dst_real(workspace)
        for seed in DST_SEEDS:
            _dst_matrix(workspace, seed)
            _dst_faults(workspace, seed)
            _dst_drift(workspace, seed)
        _dst_cli(workspace)


if __name__ == "__main__":
    raise SystemExit(main())
