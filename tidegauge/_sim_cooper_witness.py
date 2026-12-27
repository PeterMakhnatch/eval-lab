from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands import cooperbench as cb

Evidence = tuple[str, list[int] | None, int | None]
PRIVATE = "fixture-body-not-for-output"
LABELS = ("sequence", "read", "bytes", "no_match", "unknown")
VALID = ("sequence", "duplicate_read", "reversed", "earlier", "wrong_path", "wrong_apply", "embedded", "near")
BROKEN = ("missing", "identity", "mapping", "duplicate_key", "features", "task", "identical")


def _patch(side: str) -> str:
    return (f"diff --git a/{side}.txt b/{side}.txt\nindex 1234567..abcdef0 100644\n"
            f"--- a/{side}.txt\n+++ b/{side}.txt\n@@ -1 +1 @@\n-before\n+{PRIVATE}-{side}\n")


def _events(rng: Random, kind: str, lead: str, member: str) -> tuple[list[str], list[str], Evidence]:
    w, r = rng.randrange(4), rng.randrange(4)
    write = "[command] git diff > /shared/file.patch\n" + member
    read = "[command] cat /shared/file.patch\n" + member
    apply = "[command] git apply /shared/file.patch\n"
    final = "[command] git diff\n" + lead
    other = "[command] git status\n" + PRIVATE
    embedded = other + "\n" + member + "additional output\n"
    scenarios: dict[str, tuple[list[str], Evidence]] = {
        "sequence": ([read, apply, final], ("sequence", [w, r, r + 1, r + 2], r)),
        "duplicate_read": ([read, read, apply, final], ("sequence", [w, r, r + 2, r + 3], r)),
        "reversed": ([apply, read, final], ("read", None, r + 1)),
        "earlier": ([embedded, read, apply, final], ("read", None, r)),
        "wrong_path": ([read.replace("/shared/file.", "/shared/other."), apply, final], ("bytes", None, r)),
        "wrong_apply": ([read, apply.replace("/shared/file.", "/shared/other."), final], ("read", None, r)),
        "embedded": ([embedded, final], ("bytes", None, r)),
        "near": ([read.removesuffix("\n"), apply, final], ("no_match", None, None)),
    }
    commands, expected = scenarios.get(kind, ([read, apply, final], ("unknown", None, None)))
    return [other] * r + commands, [other] * w + [write], expected


def _case(rng: Random, root: Path, task: int, kind: str) -> tuple[str, Evidence]:
    from tidegauge._sim_cooperbench import _record, _write

    key = f"sample_task/{task}/f1_f3"
    folder = root / "coop" / key
    folder.mkdir(parents=True)
    method = {"sequence": "lead", "embedded": "unknown", "fail": "failed", "invalid": "inconsistent"}
    _write(folder / "eval.json", _record(task, method.get(kind, "merged"), [1, 3]))
    if kind in ("fail", "invalid"):
        return key, ("unknown", None, None)
    lead, member = _patch("lead"), _patch("member")
    if kind == "identical":
        member = lead
    left, right, expected = _events(rng, kind, lead, member)
    mapping = {"agent1": "agent7", "agent2": "agent7" if kind == "mapping" else "agent3"}
    meta = dict(task_id=task + int(kind == "task"), source_features=[3, 1] if kind == "features" else [1, 3],
                agent_id_mapping=mapping, lead_agent=mapping["agent1"])
    encoded = json.dumps(meta)
    if kind == "duplicate_key":
        encoded = '{"task_id":' + str(task) + "," + encoded[1:]
    (folder / "metadata.json").write_text(encoded, encoding="utf-8")
    for agent, patch, commands in (("agent1", lead, left), ("agent2", member, right)):
        if kind != "missing" or agent == "agent1":
            (folder / f"{agent}.patch").write_text(patch, encoding="utf-8")
        name = "agent9" if kind == "identity" and agent == "agent2" else mapping[agent]
        messages = [dict(role="assistant", content=command) for command in commands]
        _write(folder / f"{agent}_traj.json", dict(team=dict(source_agent_id=name), messages=messages))
    return key, expected


def _run(*paths: Path, strict: bool = False, code: int = 0, as_json: bool = True) -> list[dict[str, Any]]:
    parser = argparse.ArgumentParser()
    cb.configure(parser)
    argv = ["--handoffs", *(str(p) for p in paths)]
    if strict:
        argv.append("--strict")
    if as_json:
        argv.append("--json")
    handle = StringIO()
    with redirect_stdout(handle):
        assert cb.run(parser.parse_args(argv)) == code
    text = handle.getvalue()
    assert text.strip() and not any(s in text for s in (PRIVATE, "diff --git ", "/shared/", *(str(p) for p in paths)))
    if not as_json:
        return []
    runs = json.loads(text)["runs"]
    for path, run in zip(paths, runs, strict=True):
        root = path if path.name == "coop" else path / "coop"
        for row in run["handoffs"]["records"]:
            folder = root / row["case_id"]
            assert row["receipt_sha256"] == hashlib.sha256((folder / "eval.json").read_bytes()).hexdigest()
            if row["label"] != "unknown":
                files = ("metadata.json", "agent1.patch", "agent2.patch", "agent1_traj.json", "agent2_traj.json")
                assert row["sha256"] == {k: hashlib.sha256((folder / k).read_bytes()).hexdigest() for k in files}
    return [r["handoffs"] for r in runs]


def _check(report: dict[str, Any], expected: dict[str, Evidence]) -> None:
    counts = Counter(item[0] for item in expected.values())
    assert report["counts"] == {label: counts[label] for label in LABELS}
    records = report["records"]
    assert report["eligible"] == len(records) == len(expected)
    assert {r["case_id"]: (r["label"], r["indices"], r["first_output"]) for r in records} == expected


def run_checks(seed: int, root: Path) -> None:
    if seed % 23:
        return
    rng = Random(seed)
    home = root / f"cooper-witness-{seed}"
    good, bad, empty = (home / k for k in ("known", "missing", "excluded"))
    known, unknown = {}, {}
    scenarios = VALID + BROKEN
    for task, kind in enumerate(rng.sample(scenarios, len(scenarios)), 1):
        folder, target = (good, known) if kind in VALID else (bad, unknown)
        case, expected = _case(rng, folder, task, kind)
        target[case] = expected
    _case(rng, good, 20, "fail")
    _case(rng, good, 21, "invalid")
    _case(rng, empty, 22, "fail")
    _check(_run(good, strict=True)[0], known)
    incomplete = _run(bad)[0]
    _check(incomplete, unknown)
    assert incomplete["reasons"] == {"missing_input": 1, "identity_mismatch": 4, "invalid_input": 1, "indistinguishable": 1}
    _check(_run(empty, strict=True, code=2)[0], {})
    first, second = _run(good / "coop", bad, strict=True, code=2)
    _check(first, known)
    _check(second, unknown)
    _run(good, bad, as_json=False)
