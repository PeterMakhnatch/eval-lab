from __future__ import annotations

import argparse
import json
import os
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands import cooperbench as cb

Row = dict[str, Any]
SECRET = "private-grade-do-not-copy"
LEFT = ("lead", "merged", "identical", "failed", "conflict", "null", "inconsistent", "error", "skipped",
        "fallback", "unknown", "absent", "merged")
RIGHT = ("merged", "lead", "failed", "failed", "merged", "merged", "failed", "null", "lead",
         "identical", "unknown", "merged", "merged")


def _feature(n: int, passed: bool) -> Row:
    return {"feature_id": n, "passed": passed, "exit_code": int(not passed),
            "tests_passed": int(passed), "tests_failed": int(not passed), "test_output": SECRET}


def _record(task: int, kind: str, ids: list[int]) -> Row:
    both = kind not in ("failed", "conflict", "null", "error")
    merge: Row = {"status": "clean", "strategy": "naive", "diff": SECRET}
    applied = {"agent1": "applied", "agent2": "applied"}
    row: Row = {"repo": "sample_task", "task_id": task, "features": ids, "setting": "coop", "both_passed": both,
                "feature1": _feature(ids[0], both), "feature2": _feature(ids[1], both),
                "merge": merge, "apply_status": applied, "error": None}
    if kind in ("lead", "fallback"):
        merge.update(status="conflicts", strategy="solo-agent1")
        if kind == "fallback":
            applied["agent2"] = "failed"
            merge["status"] = "missing_input"
        return {k: v for k, v in row.items() if k not in ("repo", "task_id", "features", "setting")}
    if kind == "identical":
        merge.update(status="identical", strategy="skip-merge-identical")
        for f in ("feature1", "feature2"):
            del row[f]["feature_id"]
    if kind in ("null", "error"):
        return dict(row, feature1=None, feature2=None, merge={}, apply_status={}, eval="fail", score=0,
                    verified=False, correct=False, error=SECRET if kind == "error" else None)
    if kind == "conflict":
        merge["status"] = "conflicts"
        for f in ("feature1", "feature2"):
            row[f].update(exit_code=None, tests_failed=0)
    if kind == "unknown":
        del row["apply_status"]
    if kind == "skipped":
        applied["agent2"] = "skipped"
    if kind == "inconsistent":
        row["feature2"] = _feature(ids[1], False)
    return row


def _write(path: Path, row: Row) -> None:
    path.write_text(json.dumps(row, sort_keys=True), encoding="utf-8")


def _arm(rng: Random, root: Path, step: int, kinds: tuple[str, ...]) -> None:
    assert len(kinds) == 13
    for index in rng.sample(range(13), 13):
        ids = [3, 1] if kinds == RIGHT and index == 12 else [1, 3]
        task = step + index
        folder = root / "coop" / "sample_task" / str(task) / f"f{ids[0]}_f{ids[1]}"
        folder.mkdir(parents=True)
        if kinds[index] != "absent":
            _write(folder / "eval.json", _record(task, kinds[index], ids))


def _cli(*paths: Path, as_json: bool) -> str:
    parser = argparse.ArgumentParser()
    cb.configure(parser)
    argv = [str(p) for p in paths] + (["--json"] if as_json else [])
    output = StringIO()
    with redirect_stdout(output):
        assert cb.run(parser.parse_args(argv)) == 0
    rendered = output.getvalue()
    assert SECRET not in rendered and all(str(p) not in rendered for p in paths)
    return rendered


def _reject(root: Path) -> None:
    try:
        cb.build(root)
    except ValueError as error:
        assert SECRET not in str(error) and str(root) not in str(error)
    else:
        raise AssertionError("accepted invalid input")


def _faults(rng: Random, root: Path, step: int) -> None:
    base = _record(step, "merged", [1, 3])
    folder = root / "coop" / "sample_task" / str(step) / "f1_f3"
    folder.mkdir(parents=True)
    path = folder / "eval.json"
    broken = [dict(base, task_id=step + 1), dict(base, features=[3, 1]), dict(base, repo=SECRET),
              dict(base, features=[True, 3]), dict(base, feature2=_feature(9, True)),
              dict(base, setting="solo"), dict(base, both_passed=1), dict(base, field=float("nan"))]
    payloads = [json.dumps(r).encode() for r in broken]
    payloads += [b'{"both_passed":false,"both_passed":true}', b'{"field":1e900,"both_passed":false}',
                 b'\xff', b'{"error":', b"{}", b"", b"[]"]
    for raw in rng.sample(payloads, len(payloads)):
        path.write_bytes(raw)
        _reject(root)
    with path.open("wb") as stream:
        stream.truncate(cb.MAX_FILE + 1)
    _reject(root)
    path.unlink()
    private = root / SECRET
    _write(private, base)
    path.symlink_to(private.resolve())
    _reject(root)
    path.unlink()
    os.mkfifo(path)
    _reject(root)
    path.unlink()
    _write(path, base)
    extra = folder.parent / "f2_f3"
    extra.symlink_to(folder.resolve())
    _reject(root)
    extra.unlink()
    extra = folder.parent / "f01_f3"
    extra.mkdir()
    _reject(root)
    extra.rmdir()
    _reject(root / SECRET)
    _reject(root / "missing")


def _contradictions(rng: Random, root: Path, step: int) -> None:
    base = _record(step, "merged", [1, 3])
    path = root / "coop" / "sample_task" / str(step) / "f1_f3" / "eval.json"
    broken = [dict(base, score=0), dict(base, error=SECRET), dict(base, eval="fail"), dict(base, verified=False),
              dict(base, feature1=None), dict(base, feature1=dict(base["feature1"], tests_passed=0)),
              dict(base, feature1=dict(base["feature1"], exit_code=3)),
              dict(base, merge={"status": "conflicts", "strategy": "naive"}),
              dict(base, merge={"status": "clean", "strategy": "solo-agent1"})]
    for row in rng.sample(broken, len(broken)):
        _write(path, row)
        report = cb.build(root)["runs"][0]
        assert report["saved_passes"] == report["outcomes"]["inconsistent"] == 1
        assert report["outcomes"]["pass"] == sum(report["passed_by_method"].values()) == 0
        assert SECRET not in json.dumps(report)


def run_checks(seed: int, root: Path) -> None:
    rng = Random(seed)
    step = rng.randint(0, 10000)
    folder = root / f"cooperbench-{seed}"
    left, right, copy = folder / "left", folder / "right", folder / SECRET
    _arm(rng, left, step, LEFT)
    _arm(rng, right, step, RIGHT)
    _arm(rng, copy, step, LEFT)
    result = json.loads(_cli(left, right / "coop", as_json=True))
    first, second = result["runs"]
    assert first == cb.build(copy / "coop")["runs"][0] == cb.build(left)["runs"][0]
    assert first["sha256"] != second["sha256"] and len(first["sha256"]) == 64
    assert first["cases"] == 13 and first["receipts"] == 12
    assert first["outcomes"] == {"pass": 7, "fail": 2, "error": 1, "unmeasured": 2, "inconsistent": 1}
    assert first["saved_passes"] == 8 and first["saved_failures"] == 4
    assert first["identity_checks"] == {"full": 10, "partial": 2, "path_only": 1}
    assert first["failed_by_method"]["two_applied"] == first["failed_by_method"]["unknown"] == 1
    assert first["passed_by_method"] == {"two_applied": 2, "lead_only": 2, "identical": 1, "unknown": 2}
    assert first["lead_only_by_status"] == {"conflicts": 1, "missing_input": 1}
    assert first["skipped_patch"] == 1 and first["merge_status"]["conflicts"] == 2
    pair = result["comparison"]
    assert pair["matched"] == 12 and pair["paired"] == 8 and pair["excluded"] == 4
    assert pair["first_only"] == pair["second_only"] == 1
    assert pair["pass_to_pass"] == 5 and pair["fail_to_pass"] == pair["pass_to_fail"] == pair["fail_to_fail"] == 1
    moves = {(r["first"], r["second"]): r["count"] for r in pair["transitions"]}
    assert sum(moves.values()) == 12 and moves["lead_only", "two_applied"] == moves["two_applied", "lead_only"] == 1
    assert "Lead only" in _cli(left, right, as_json=False)
    assert json.loads(_cli(left / "coop", as_json=True))["comparison"] is None
    _faults(rng, folder / "faults", step)
    _contradictions(rng, folder / "faults", step)
