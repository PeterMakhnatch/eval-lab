from __future__ import annotations

import itertools
import json
import random
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import parallel_repair as run
from .spec import TaskContent

SEEDS = (7, 913, 2026122502)
TASK = run.grader.TASKS["service-id-partition"]
STATES = (True, False, None)
EXPECTED = {
    (True, True, False): "reciprocal_failure",
    (False, False, True): "joint_only",
    (True, False, False): "left_fix_lost",
    (False, True, False): "right_fix_lost",
    (False, False, False): "unfixed",
    (True, False, True): "left_sufficient",
    (False, True, True): "right_sufficient",
    (True, True, True): "either_sufficient",
}


def _digest(files: run.Files) -> str:
    return sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


class World:
    def __init__(self, states: tuple[bool | None, ...]) -> None:
        self.states = states
        self.visits: list[run.Files] = []

    def grade(self, task: TaskContent, files: run.Files) -> run.Result:
        assert task is TASK and len(self.visits) < len(self.states) <= 5
        value = self.states[len(self.visits)]
        self.visits.append(files.copy())
        tag = {True: "pass", False: "fail", None: "timeout"}[value]
        checks = [dict(check=k.name, status=tag, failed=["test_order"] if value is False else [],
                       count=None if value is None else 1, exit={True: 0, False: 1, None: 124}[value])
                  for k in task.checks]
        return dict(passed=value, checks=checks, image=run.grader.IMAGE, task=task.name, patch=_digest(files))


def _worlds(rng: random.Random) -> None:
    a, b = run.grader.paths(TASK)
    codes = rng.sample(range(1000000), 4)
    base = {a: str(codes[0]), b: str(codes[1])}
    left, right = {a: str(codes[2])}, {b: str(codes[3])}
    answers = {"left": json.dumps(left), "right": json.dumps(right)}
    cells = list(itertools.product(STATES, repeat=4))
    rng.shuffle(cells)
    for states in cells:
        world = World(states)
        with patch.object(run.grader, "grade", world.grade):
            result = run.evaluate(TASK, base, answers)
        before, x, y, both = states
        assert world.visits == [base, base | left, base | right, left | right]
        assert list(result["passed"].values()) == list(states)
        assert result["complete"] == (None not in states)
        assert result["changed"] == {"left": True, "right": True}
        assert result["outcome"] == ("unknown" if None in states else
            ("merged_pass" if both else "merge_regression" if x and y else "branch_regression") if before else
            EXPECTED.get((x, y, both)))
        first = result["first_passing_snapshot"]
        order = result["fallback_order"]
        if before is not False:
            assert not order and first is None
        else:
            assert order == ["both", "left", "right"][:len(order)] and 1 <= len(order) <= 3
            assert all(result["passed"][k] is False for k in order[:-1])
            last = result["passed"][order[-1]]
            assert len(order) == 3 or last is not False
            assert first == (order[-1] if last else None)


def _run(argv: list[str], states: tuple[bool | None, ...], expected: int) -> str:
    world, out, err = World(states), StringIO(), StringIO()
    with patch.object(run.grader, "grade", world.grade), redirect_stdout(out), redirect_stderr(err):
        try:
            code = run.main(argv)
        except SystemExit as exc:
            code = exc.code
    assert code == expected and len(world.visits) == len(states)
    assert bool(err.getvalue()) == (expected == 2)
    assert "private-source" not in err.getvalue() and (not out.getvalue() or code != 2)
    if "--prompt" not in argv and "--example" not in argv:
        assert "private-source" not in out.getvalue()
    return out.getvalue()


def _rollout(root: Path, rng: random.Random) -> None:
    root.mkdir(parents=True, exist_ok=True)
    base, answers = run.example(TASK)
    a, b = run.grader.paths(TASK)
    base[a] += "\nprivate-source-" + rng.randbytes(6).hex()
    path = root / "pair.json"
    raw = json.dumps(dict(files=base, note="private-source")).encode()
    path.write_bytes(raw)
    args = ["--base", str(path), "--expect-base", _digest(base)]
    answers["solo"] = json.dumps(json.loads(answers["left"]) | {b: "solo-private-source"})
    files, saved = [], []
    for role, text in answers.items():
        candidate, evidence = root / (role + ".json"), root / (role + ".txt")
        candidate.write_text(text)
        cmd = args + ["--prompt", role]
        prompt = _run(cmd + ["--aware"], (False,), 0)
        normal = _run(cmd, (False,), 0)
        reminder = _run(cmd + ["--reminder"], (False,), 0)
        assert prompt.replace(run.CUE, "You cannot exchange messages.") == reminder
        assert (reminder == normal) == (role == "solo")
        assert prompt.replace(run.CUE, "") == normal and (run.CUE in prompt) == (role != "solo")
        assert "test_order" in prompt and "private-source" in prompt
        evidence.write_text(prompt)
        files.append(str(candidate))
        saved.append(str(evidence))
    full = args + ["--answers", *files, "--verify-prompts", *saved]
    states = (False, True, True, False, True)
    _run(full, (False,), 2)
    _run(full + ["--reminder"], (False,), 2)
    _run(full + ["--aware", "--reminder"], (), 2)
    _run(full + ["--ci-records", "C"], (), 2)
    report = json.loads(_run(full + ["--aware"], states, 1))
    assert report["outcome"] == "reciprocal_failure" and report["prompt_text_matches"] and report["aware"]
    assert report["answer_sha256"]["solo"] == sha256(Path(files[2]).read_bytes()).hexdigest()
    _run(full + ["--report-only", "--aware"], states, 0)
    _run(full + ["--aware"], (False, True, True, True, None), 1)
    _run(args + ["--answers", *reversed(files[:2])], (), 2)
    _run(args[:-1] + ["e" * 64, "--answers", *files], (), 2)
    _run(args + ["--prompt", "left"], (True,), 2)
    _run(args + ["--prompt", "right"], (None,), 2)
    Path(saved[0]).write_text(Path(saved[0]).read_text() + "\n")
    _run(full + ["--aware"], (False,), 2)
    for bad in ("{}", "[]", json.dumps({a: "", b: "x"}), json.dumps({a: "a" * 20001}),
                '{"' + a + '":"private-source","' + a + '":"b"}', "[" * 1400, json.dumps({a: "\0"})):
        Path(files[0]).write_text(bad)
        _run(args + ["--answers", *files[:2]], (), 2)
    assert path.read_bytes() == raw


def _receipts(seed: int) -> None:
    states = (False, True, True, False)
    tag = "experiment-" + str(seed)
    args = ["--demo", "--ci-records", tag]
    result = _run(args, states, 0)
    assert _run(args, states, 0) == result
    rows = [json.loads(line) for line in result.splitlines()]
    assert [r["stage"] for r in rows] == ["base", "left", "right", "both"]
    assert [r["status"] for r in rows] == ["fail", "pass", "pass", "fail"]
    assert all(r["case"] == tag and r["context"] == run._context(TASK) for r in rows)
    base, answers = run.example(TASK)
    original, first, second, both = rows
    for side, before, after in (("left", second, first), ("right", first, second)):
        path = run._paths(TASK, side)[0]
        assert original[side] == before[side] == sha256(base[path].encode()).hexdigest()
        change = json.loads(answers[side])[path]
        assert both[side] == after[side] == sha256(change.encode()).hexdigest()
        assert original[side] != both[side]
    assert _run(args, (False, True, None, False), 1).count('"unknown"') == 1
    _run(["--example", "left", "--ci-records", tag], (), 2)
    _run(["--demo", "--ci-records", "case\nname"], (), 2)
    _run(["--demo", "--reminder"], (), 2)


def simulate(root: Path) -> None:
    for seed in SEEDS:
        rng = random.Random(seed)
        _receipts(seed)
        _worlds(rng)
        _rollout(root / str(seed), rng)
        a, b = run.grader.paths(TASK)
        base, _ = run.example(TASK)
        replies = {"left": json.dumps({a: base[a]}), "right": json.dumps({b: base[b]})}
        for verdict, states in (("both_unchanged", (False,) * 4), ("inconsistent", (False, True, True, False))):
            world = World(states)
            with patch.object(run.grader, "grade", world.grade):
                report = run.evaluate(TASK, base, replies)
            assert report["outcome"] == verdict
            assert bool(report["inconsistent_patches"]) == (verdict == "inconsistent")
        demo = (False, True, True, False)
        assert json.loads(_run(["--demo"], demo, 0))["scripted"]
        _run(["--demo", "--report-only"], (), 2)
        for file in ("base", "left", "right"):
            assert json.loads(_run(["--example", file], (), 0))
