from __future__ import annotations

import json
import os
import random
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import falsify_loop
from .probe_calibration import (
    UNMEASURED_CODES,
    Reference,
    build_parser,
    calibrate,
    calibrate_run,
    discover,
    main,
    render_markdown,
    select_runs,
    summarize,
)

SEEDS = (2026121903, 2026121904)


def _dst_forbidden(*args: object) -> Any:
    raise AssertionError(f"skipped run reached a reference or probe: {args!r}")


def _dst_newest(mtimes: dict[str, int], names: Sequence[str], limit: int) -> set[str]:
    newer = {name: sum(mtimes[other] > mtimes[name] or (mtimes[other] == mtimes[name] and other > name)
                       for other in names) for name in names}
    return {name for name in names if newer[name] < limit}


def _dst_select(runs: Path, mtimes: dict[str, int]) -> None:
    names = sorted(mtimes)
    found = discover([runs])
    assert [run_dir.name for run_dir in found] == names and select_runs(found) == found
    assert [run_dir.name for run_dir in select_runs(found, "cal-b-")] == ["cal-b-00", "cal-b-01", "cal-b-02", "cal-b-03"]
    assert select_runs(found, "zzz") == [] and select_runs(found, "zzz", 3) == []
    for prefix in (None, "cal-a-"):
        pool = [name for name in names if prefix is None or name.startswith(prefix)]
        for limit in range(1, len(pool) + 2):
            chosen = select_runs(found, prefix, limit)
            assert chosen == sorted(chosen) and len(chosen) == min(limit, len(pool))
            assert {run_dir.name for run_dir in chosen} == _dst_newest(mtimes, pool, limit)
    assert select_runs([runs / "cal-a-04", runs / "cal-a-05"], None, 1) == [runs / "cal-a-05"]
    full = calibrate([runs], _dst_forbidden, _dst_forbidden)
    assert full["statuses"] == {"measured": 0, "unmeasured": 0, "skipped": len(names)}
    part = calibrate([runs], _dst_forbidden, _dst_forbidden, None, "cal-a-", 3)
    assert part["statuses"] == {"measured": 0, "unmeasured": 0, "skipped": 3}
    prefixed = [name for name in names if name.startswith("cal-a-")]
    assert {Path(run["run_dir"]).name for run in part["runs"]} == _dst_newest(mtimes, prefixed, 3)


def _dst_cli(runs: Path, mtimes: dict[str, int]) -> None:
    with redirect_stdout(StringIO()) as out:
        assert main([str(runs), "--sandbox", "host", "--json", "--label-prefix", "cal-b-", "--limit", "2"]) == 0
    report = json.loads(out.getvalue())
    expected = _dst_newest(mtimes, [name for name in mtimes if name.startswith("cal-b-")], 2)
    assert {Path(run["run_dir"]).name for run in report["runs"]} == expected and len(expected) == 2
    assert report["statuses"]["skipped"] == 2
    for argv in (["--limit", "0"], ["--limit", "-3"], ["--limit", "x"], ["--label-prefix", ""]):
        with redirect_stderr(StringIO()) as err:
            try:
                main([str(runs), "--sandbox", "host", *argv])
            except (SystemExit, ValueError) as exc:
                assert argv[0] in err.getvalue() + str(exc), argv
                continue
        raise AssertionError(f"accepted {argv}")
    defaults = build_parser().parse_args([str(runs)])
    assert defaults.label_prefix is None and defaults.limit is None


def _stage(run: Path, rng: random.Random, codes: list[int]) -> dict[str, Any]:
    run.mkdir(parents=True)
    mode = rng.choice(("team-falsify", "falsify-loop"))
    summary = {"task": "t", "orchestration_mode": mode, "reward": rng.randrange(2)}
    (run / "summary.json").write_text(json.dumps(summary), "utf-8")
    probes = [{"name": f"p{i}", "code": str(i)} for i in range(len(codes))]
    (run / "falsifier.stdout.log").write_text(json.dumps({"probes": probes}), "utf-8")
    return falsify_loop.run_probes(probes, lambda code: (codes[int(code)], ""))


def _write(run: Path, findings: dict[str, Any]) -> None:
    (run / "falsifier_findings.json").write_text(json.dumps(findings), "utf-8")


def _exits(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    ref = Reference(root / "gold", root / "seed", "fixture", root)
    cases = [(1, 0, False), (1, 1, None), (0, 0, None), (0, 1, None)]
    runs = []
    for rc in rng.sample(sorted(UNMEASURED_CODES), len(UNMEASURED_CODES)):
        for code, gold, expected in rng.sample(cases, len(cases)):
            run = root / f"{rc}-{code}-{gold}"
            _write(run, _stage(run, rng, [rc, code]))
            calls: list[Path] = []

            def execute(tree: Path, source: str, result: int = gold, log: list[Path] = calls) -> tuple[int, str]:
                assert source == "1" and tree in (ref.gold, ref.seed), (seed, source)
                log.append(tree)
                return (result if tree == ref.gold else 1), "fake"

            row = calibrate_run(run, lambda *_: ref, execute)
            runs.append(row)
            assert row["status"] == "measured" and row["pass2"] and row["misled"] is expected, (seed, row)
            assert calls == ([ref.gold, ref.seed] if code == gold == 0 else [ref.gold]), (seed, calls)
            first = row["probes"][0]
            assert first["candidate_rc"] == rc and first["label"] == "unmeasured"
            assert first["gold_rc"] is first["seed_rc"] is None and not first["candidate_passed"]
    report = summarize(runs)
    total = report["total"]
    n = len(UNMEASURED_CODES)
    assert total["labels"]["unmeasured"] == total["pass2_runs"] == n * len(cases)
    assert total["unresolved_pass2_runs"] == 3 * n and total["misled_rate"] == 0
    assert total["precision"] == 0.5 and total["mean_reward"]["misled"] is None
    assert f"{3 * n} unresolved fix passes" in render_markdown(report)


def _rejections(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    faults = ("total", "count", "rc", "pass", "empty", "flag", "seat", "null", "timeout", "type")
    for fault in rng.sample(faults, len(faults)):
        run = root / fault
        findings = _stage(run, rng, [] if fault == "empty" else [1])
        if fault in ("total", "count"):
            findings["probes_total" if fault == "total" else "probes_failed"] = True
        elif fault in ("rc", "pass", "null", "type"):
            findings["probes"][0]["rc"] = {"rc": True, "pass": 0, "null": None, "type": "1"}[fault]
        elif fault == "seat":
            summary = run / "summary.json"
            data = json.loads(summary.read_bytes())
            data["seats"] = {"falsifier": {"timed_out": True}}
            summary.write_text(json.dumps(data), "utf-8")
        elif fault != "empty":
            findings["falsifier_timed_out"] = True if fault == "timeout" else 0
        _write(run, findings)
        row = calibrate_run(run, _dst_forbidden, _dst_forbidden)
        assert row["status"] == "unmeasured" and row["reason"], (seed, fault, row)
    old = root / "legacy"
    legacy = _stage(old, rng, [0, 1])
    for result in legacy["probes"]:
        del result["rc"]
    _write(old, legacy)
    ref = Reference(old, old, "legacy", old)
    row = calibrate_run(old, lambda *_: ref, lambda *_: (1, ""))
    assert row["misled"] and row["probes"][1]["label"] == "false_alarm"
    assert summarize([row])["total"]["misled_rate"] == 1


def run_dst(root: Path) -> None:
    rng = random.Random(20261211)
    names = [f"cal-a-{i:02d}" for i in range(6)] + [f"cal-b-{i:02d}" for i in range(4)] + ["other-00"]
    ticks = list(range(len(names)))
    rng.shuffle(ticks)
    mtimes = {name: (1_700_000_000 + tick) * 10**9 for name, tick in zip(names, ticks, strict=True)}
    mtimes["cal-a-05"] = mtimes["cal-a-04"]
    runs = root / "runs"
    for name in names:
        (runs / name).mkdir(parents=True)
        (runs / name / "summary.json").write_text(json.dumps({"task": "t", "orchestration_mode": "solo"}), "utf-8")
        os.utime(runs / name, ns=(mtimes[name], mtimes[name]))
    _dst_select(runs, mtimes)
    _dst_cli(runs, mtimes)
    for seed in SEEDS:
        _exits(root / str(seed), seed)
        _rejections(root / str(seed), seed)
