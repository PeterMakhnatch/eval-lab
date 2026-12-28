from __future__ import annotations

import argparse
import json
import os
from contextlib import redirect_stdout
from io import StringIO
from itertools import product
from pathlib import Path
from random import Random
from typing import Any

from tidegauge import _sim_cooper_checks, _sim_cooper_impact, _sim_cooper_trees, _sim_cooper_witness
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


def _cli(*paths: Path | str, as_json: bool) -> str:
    parser = argparse.ArgumentParser()
    cb.configure(parser)
    argv = [str(p) for p in paths] + (["--json"] if as_json else [])
    output = StringIO()
    with redirect_stdout(output):
        assert cb.run(parser.parse_args(argv)) == 0
    rendered = output.getvalue()
    assert SECRET not in rendered and all(str(p) not in rendered for p in paths if isinstance(p, Path))
    return rendered


def _demo() -> None:
    report = json.loads(_cli("--demo", as_json=True))
    case = "dottxt_ai_outlines_task/1655/f5_f7"
    example = report["example"]
    assert example["case_id"] == case and example["note"]
    assert report["comparison"]["pass_to_pass"] == report["comparison"]["matched"] == 1
    version = "7348f4baa12d53c2c2d537943e7846ff8587e411"
    base = f"https://huggingface.co/datasets/CooperBench/team-coop/blob/{version}"
    names = ("cmp-full-team", "cmp-full-team-noproto")
    hashes = ("a15a9147eea6c0cf195ddbf32bb42e5d36e66c4509c73491d16ae8de834ab55a",
              "b436ff3fe86d2920060994860e188b41d29fc77de5e2d8cce6dfedc4128a1104")
    records = []
    for run, source, name, digest in zip(report["runs"], example["sources"], names, hashes, strict=True):
        assert source["url"] == f"{base}/{name}/coop/{case}/eval.json" and source["sha256"] == digest
        assert source["tests_passed"] == [76, 84]
        record, = run["records"]
        assert record["case_id"] == case and record["outcome"] == "pass"
        assert record["sha256"] != digest
        records.append(record)
    assert [r["strategy"] for r in records] == ["solo-agent1", "naive"]
    assert [r["method"] for r in records] == ["lead_only", "two_applied"]
    assert report["changes"] == [{"case_id": case, "first": records[0], "second": records[1]}]
    text = _cli("--demo", as_json=False)
    assert all(value in text for value in (case, "solo-agent1", "naive"))


def _changes(left: Path, right: Path, copy: Path, result: Row, step: int) -> None:
    records = [{r["case_id"]: r for r in run["records"]} for run in result["runs"]]
    ids = sorted(f"sample_task/{step + offset}/f1_f3" for offset in (0, 1, 9))
    for first, second, i, j in ((left, right, 0, 1), (right, left, 1, 0)):
        report = json.loads(_cli("--changes", first, second / "coop", as_json=True))
        assert report["runs"] == [result["runs"][i], result["runs"][j]]
        assert report["comparison"]["pass_to_pass"] == 5 and report["unresolved"] == 2
        expected = [{"case_id": k, "first": records[i][k], "second": records[j][k]} for k in ids]
        assert report["changes"] == expected
    text = _cli(left, right, "--changes", as_json=False)
    assert [line.split()[0] for line in text.splitlines() if line.startswith("sample_task/")] == ids
    assert all(method in text for method in ("lead_only", "identical", "two_applied"))
    same = json.loads(_cli(left, copy, "--changes", as_json=True))
    assert same["comparison"]["pass_to_pass"] == 7
    assert same["changes"] == [] and same["unresolved"] == 2
    for offset, kind in ((0, "fallback"), (2, "merged")):
        task = step + offset
        path = copy / "coop" / "sample_task" / str(task) / "f1_f3" / "eval.json"
        _write(path, _record(task, kind, [1, 3]))
    for first, second, methods in ((left, copy, ["identical", "two_applied"]), (copy, left, ["two_applied", "identical"])):
        changed = json.loads(_cli(first, second, "--changes", as_json=True))
        move, = changed["changes"]
        assert move["case_id"] == f"sample_task/{step + 2}/f1_f3"
        assert [move[arm]["method"] for arm in ("first", "second")] == methods
        assert changed["unresolved"] == 2


def _uncertainty(rng: Random) -> None:
    choices = {"fail": [0], "pass": [1], "error": [0, 1], "unmeasured": [0, 1], "inconsistent": [0, 1]}
    keys = list(choices)
    rng.shuffle(keys)
    for a, b in product(keys, repeat=2):
        first: Row = dict(cases=1, records=[dict(case_id="x", method="unknown", outcome=a)])
        second: Row = dict(cases=1, records=[dict(case_id="x", method="unknown", outcome=b)])
        deltas = [y - x for x, y in product(choices[a], choices[b])]
        result = cb._comparison(first, second)
        assert result["all_shared_net_bounds"] == [min(deltas), max(deltas)]
        assert result["paired"] == int(len(deltas) == 1)
        second["records"][0]["case_id"] = "y"
        assert cb._comparison(first, second)["all_shared_net_bounds"] is None


def _portable(rng: Random, root: Path, a: Path, b: Path, report: Row) -> None:
    demo = _cli("--demo", "--html", as_json=False)
    assert demo.count("https://huggingface.co/") == demo.count("Reduced evaluation SHA-256") == 2
    assert "Lead patch only" in demo and "Both patches applied" in demo
    assert "default-src 'none'" in demo and "<script" not in demo
    for first, second in ((a, b), (b, a), (a, a)):
        html = _cli("--html", "--changes", first, second, as_json=False)
        assert html == _cli(first, second, "--changes", "--html", as_json=False)
        assert html.startswith("<!doctype html>") and "://" not in html
        if first != second:
            assert "5 cases that passed twice, 3 changed method, 0 kept the same method and 2 had an unknown method" in html
            assert "8 had 2 usable verdicts and 4 were excluded" in html
            assert "2 total · 1 gain · 1 regression" in html and "allow 0 to 4 changes" in html
            assert all(row[side]["sha256"] in html for row in report["changes"] for side in ("first", "second"))
        else:
            assert "0 changed method" in html
    left, right = root / "many1", root / "many2"
    for task in rng.sample(range(21), 21):
        for arm, kind in ((left, "lead"), (right, "merged")):
            folder = arm / "coop" / "sample_task" / str(task) / "f1_f3"
            folder.mkdir(parents=True)
            _write(folder / "eval.json", _record(task, kind, [1, 3]))
    html = _cli(left, right, "--changes", "--html", as_json=False)
    assert html.count("Lead patch only → Both patches applied") == 21
    assert "21 cases that passed twice, 21 changed method" in html


def _invalid_options(rng: Random, left: Path, right: Path) -> None:
    invalid = [(), ("--changes",), ("--changes", left), ("--demo", left),
               (left, right, "--demo"), ("--demo", "--changes")]
    for pair in ((left,), (left, right)):
        try:
            _cli("--html", *pair, as_json=False)
        except cb.Invalid:
            continue
        raise AssertionError("expected explicit comparison")
    for args in rng.sample(invalid, len(invalid)):
        try:
            _cli(*args, as_json=rng.choice((False, True)))
        except cb.Invalid as error:
            assert SECRET not in str(error) and str(left) not in str(error)
        else:
            raise AssertionError("accepted invalid comparison arguments")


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
    step = 10 ** rng.randint(1, 4) - rng.randint(1, 9)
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
    _uncertainty(rng)
    witness = json.loads(_cli("--changes", left, right, as_json=True))
    _portable(rng, folder, left, right, witness)
    _changes(left, right, copy, result, step)
    _invalid_options(rng, left, right)
    _demo()
    _sim_cooper_impact.run_checks(seed)
    _sim_cooper_trees.run_checks(seed, root)
    _sim_cooper_witness.run_checks(seed, root)
    _sim_cooper_checks.run_checks(seed, root)
