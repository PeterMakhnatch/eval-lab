from __future__ import annotations

import argparse
import json
import os
import subprocess
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any

from tidegauge.commands import cooperbench as cb

PRIVATE = "synthetic-patch-not-for-output"
KNOWN = ("lead", "member", "either", "neither")
FAULTS = ("missing", "corrupt", "wrong_base", "disagree", "mismatch", "false_index")


def _git(repo: Path, *args: str, text: str = "") -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(repo.parent), "LC_ALL": "C",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1"}
    for role in ("AUTHOR", "COMMITTER"):
        env.update({f"GIT_{role}_NAME": "Fixture", f"GIT_{role}_EMAIL": "fixture@example.invalid",
                    f"GIT_{role}_DATE": "2001-01-01T00:00:00Z"})
    proc = subprocess.run(["git", *args], cwd=repo, input=text, env=env, capture_output=True,
                          text=True, timeout=5, check=True)
    assert len(proc.stdout) < 8192
    return proc.stdout


def _history(root: Path, rng: Random) -> tuple[str, dict[str, str]]:
    repo = root / "sample_task"
    repo.mkdir(parents=True)
    _git(repo, "init", "--bare", "--quiet", "--template=", "--object-format=sha1", "--initial-branch=main")
    blobs = {}
    for name in ("a", "b", "A", "B"):
        text = f"{PRIVATE}-{name}-{rng.getrandbits(32)}\n"
        if name == "B":
            text += "archive-boundary\n" * 305
        blobs[name] = _git(repo, "hash-object", "-w", "--stdin", text=text).strip()
    trees = {}
    for state in ("ab", "Ab", "aB", "AB"):
        entries = "".join(f"100644 blob {blobs[letter]}\t{letter.lower()}.txt\n" for letter in state)
        trees[state] = _git(repo, "mktree", text=entries).strip()
    base = _git(repo, "commit-tree", trees["ab"], "-m", "base").strip()
    assert len(base) == 40
    _git(repo, "update-ref", "refs/heads/main", base)
    patches = {key: _git(repo, "diff", "--no-ext-diff", "--no-textconv", base, trees[key], "--")
               for key in ("Ab", "aB", "AB")}
    assert patches["Ab"] + patches["aB"] == patches["AB"]
    assert len(patches["Ab"]) < 5000 < len(patches["AB"])
    return base, patches


def _case(run: Path, task: int, kind: str, base: str, patches: dict[str, str], *, reverse: bool = False) -> str:
    ids = [2, 1] if reverse else [1, 2]
    key = f"sample_task/{task}/f{ids[0]}_f{ids[1]}"
    folder = run / "coop" / key
    folder.mkdir(parents=True)
    a, b, merged = patches["Ab"], patches["aB"], patches["AB"]
    first, second = {"lead": (merged, a), "member": (a, merged), "either": (a, a)}.get(kind, (a, b))
    if kind == "false_index":
        before = first.split("index ", 1)[1].split("..", 1)[0]
        wrong = ("1" if before[0] != "1" else "2") + before[1:]
        first = first.replace("index " + before, "index " + wrong, 1)
    if kind not in ("fail", "fallback"):
        (folder / "agent1.patch").write_text(first, encoding="utf-8")
        if kind != "missing":
            (folder / "agent2.patch").write_text(PRIVATE if kind == "corrupt" else second, encoding="utf-8")
    status = "conflicts" if kind == "fallback" else "clean"
    strategy = "solo-agent1" if kind == "fallback" else "naive"
    diff = a if kind in ("either", "mismatch") else merged
    passed = kind != "fail"
    row: dict[str, Any] = {"repo": "sample_task", "task_id": task, "features": ids, "setting": "coop",
                           "both_passed": passed, "merge": {"status": status, "strategy": strategy, "diff": diff[:5000]},
                           "apply_status": {"agent1": "applied", "agent2": "applied"}, "error": None}
    for i, feature in enumerate(ids, 1):
        revision = "a" * 40 if kind == "wrong_base" or (kind == "disagree" and i == 2) else base
        row[f"feature{i}"] = dict(feature_id=feature, passed=passed, exit_code=int(not passed), tests_passed=int(passed),
                                  tests_failed=int(not passed), test_output=f"Reset to base: {revision}\n")
    (folder / "eval.json").write_text(json.dumps(row, sort_keys=True), encoding="utf-8")
    return key


def _report(*args: str | Path, code: int = 0) -> dict[str, Any]:
    parser = argparse.ArgumentParser()
    cb.configure(parser)
    output = StringIO()
    with redirect_stdout(output):
        assert cb.run(parser.parse_args([*(str(a) for a in args), "--json"])) == code
    raw = output.getvalue()
    assert PRIVATE not in raw and all(str(p) not in raw for p in args if isinstance(p, Path))
    return json.loads(raw)


def _portable(*args: str | Path, code: int) -> str:
    parser = argparse.ArgumentParser()
    cb.configure(parser)
    output = StringIO()
    with redirect_stdout(output):
        assert cb.run(parser.parse_args([*(str(a) for a in args), "--html"])) == code
    raw = output.getvalue()
    assert PRIVATE not in raw and all(str(p) not in raw for p in args if isinstance(p, Path))
    assert ("Exit 2" in raw) == (code == 2)
    return raw


def _run(*args: str | Path, code: int = 0) -> list[dict[str, Any]]:
    return _report(*args, code=code)["runs"]


def _check(report: dict[str, Any], expected: dict[str, str]) -> None:
    trees = report["trees"]
    counts = {label: list(expected.values()).count(label) for label in (*KNOWN, "unknown")}
    assert trees["eligible"] == len(expected) == len(trees["records"])
    assert trees["counts"] == counts
    assert {r["case_id"]: r["label"] for r in trees["records"]} == expected
    for record in trees["records"]:
        if record["label"] == "unknown":
            assert record["reason"]
        else:
            assert record["reason"] is None
            assert record["archive_match"] == ("full" if record["label"] == "either" else "prefix")
            actual = record["trees"]
            hits = {side for side in ("lead", "member") if actual[side] == actual["both"]}
            assert hits == {"lead": {"lead"}, "member": {"member"}, "either": {"lead", "member"}, "neither": set()}[record["label"]]


def _comparison(root: Path, bases: Path, base: str, patches: dict[str, str], rng: Random) -> None:
    first, second = root / "first", root / "second"
    swapped = {"Ab": patches["aB"], "aB": patches["Ab"], "AB": patches["AB"]}
    old, new = patches["Ab"].splitlines()[1].split()[1].split("..")
    short = patches["Ab"].replace(f"index {old}..{new}", f"index {old[:-1]}..{new[:-1]}", 1)
    variations = (
        (10, "lead", "neither", swapped, True, True),
        (2, "member", "neither", patches, False, False),
        (7, "either", "lead", patches | {"Ab": short}, False, True),
        (19, "lead", "lead", patches, True, True),
    )
    rows = []
    for task, left, right, source, same_patch, same_tree in rng.sample(variations, len(variations)):
        key = _case(first, task, left, base, patches)
        assert key == _case(second, task, right, base, source)
        if left != right:
            rows.append(dict(case_id=key, first=left, second=right,
                             same_member_patch=same_patch, same_member_tree=same_tree))
    _case(first, 22, "lead", base, patches)
    _case(second, 22, "fallback", base, patches)
    args = ("--changes", "--base-repos", bases, first, second / "coop", "--strict")
    compared = _report(*args)["tree_changes"]
    rows.sort(key=lambda r: r["case_id"])
    assert compared == dict(matched=4, comparable=4, comparable_same_member=2, unknown=0, different_bases=0,
                            changed=3, same_member_patch=1, records=rows)
    assert "tree_changes" not in _report("--changes", first, second)
    repo = bases / "sample_task"
    tree = _git(repo, "rev-parse", base + "^{tree}").strip()
    other = _git(repo, "commit-tree", tree, "-m", "different base").strip()
    assert other != base
    _case(first, 24, "member", base, patches)
    _case(second, 24, "neither", other, patches)
    assert _report(*args, code=2)["tree_changes"] == compared | dict(matched=5, different_bases=1)
    _case(first, 25, "missing", base, patches)
    _case(second, 25, "lead", base, patches)
    assert _report(*args, code=2)["tree_changes"] == compared | dict(matched=6, unknown=1, different_bases=1)
    page = _portable(*args, code=2)
    assert page.index("Same member source patch") < page.index("Different member source patch")
    assert "Different base commits" in page and "missing_patch" in page and "Unknown reconstruction" in page
    assert "We could compare 4" in page and "changed in 3" in page
    ordered, reversed_pair = root / "ordered", root / "reversed"
    _case(ordered, 31, "lead", base, patches)
    _case(reversed_pair, 31, "neither", base, swapped, reverse=True)
    assert "tree_changes" not in _report("--base-repos", bases, ordered, reversed_pair, "--strict")
    none = _report("--base-repos", bases, ordered, reversed_pair, "--changes", "--strict", code=2)
    page = _portable("--base-repos", bases, ordered, reversed_pair, "--changes", "--strict", code=2)
    assert "We could compare 0" in page and "Excluded pairs" not in page
    assert none["tree_changes"] == dict(matched=0, comparable=0, comparable_same_member=0, unknown=0,
                                        different_bases=0, changed=0, same_member_patch=0, records=[])


def run_checks(seed: int, root: Path) -> None:
    rng = Random(seed)
    home = root / f"cooper-trees-{seed}"
    bases, valid, invalid, empty = (home / name for name in ("bases", "valid", "invalid", "empty"))
    if seed % 131:
        return
    base, patches = _history(bases, rng)
    expected, broken = {}, {}
    for i, kind in enumerate(rng.sample(KNOWN + FAULTS, len(KNOWN + FAULTS)), 1):
        if kind in KNOWN:
            expected[_case(valid, i, kind, base, patches)] = kind
        else:
            broken[_case(invalid, i, kind, base, patches)] = "unknown"
    _case(valid, 11, "fail", base, patches)
    _case(valid, 12, "fallback", base, patches)
    _case(empty, 13, "fail", base, patches)
    try:
        _run("--strict", valid)
    except cb.Invalid:
        pass
    else:
        raise AssertionError("strict mode requires base repositories")
    _check(_run("--base-repos", bases, valid, "--strict")[0], expected)
    incomplete = _run("--base-repos", bases, invalid)[0]
    _check(incomplete, broken)
    assert incomplete["trees"]["reasons"] == {"missing_patch": 1, "unsupported_patch": 1, "missing_base": 2, "diff_mismatch": 1, "blob_mismatch": 1}
    _check(_run("--base-repos", bases, empty, "--strict", code=2)[0], {})
    first, second = _run("--base-repos", bases, valid / "coop", invalid, "--strict", code=2)
    _check(first, expected)
    _check(second, broken)
    _comparison(home / "cross", bases, base, patches, rng)
    assert _git(bases / "sample_task", "rev-parse", "HEAD").strip() == base
