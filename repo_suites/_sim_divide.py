from __future__ import annotations

import json
from pathlib import Path
from random import Random
from unittest.mock import patch

from . import divide as d


def _responses(task: d.TaskContent, rng: Random) -> list[d.Row]:
    replies = []
    for i, key in enumerate(d.SLOTS):
        files = {name: f"private_{i}_{rng.getrandbits(64)}" for name in d._assignment(task, key)}
        replies.append(dict(files=files, model="private-model", tokens=rng.randint(30, 1000)))
    return replies


def _run(task: d.TaskContent, path: Path, rng: Random) -> None:
    replies = _responses(task, rng)
    with patch.object(d, "_invoke", side_effect=replies) as invoke:
        d.collect(task, Path(__file__), path)
    questions = [row.args[1] for row in invoke.call_args_list]
    assert len(questions) == 5 and questions[0] == questions[3]
    assert all(f not in text for text in questions for f in task.hidden_files)
    assert all("private_" not in text for text in questions[:-1])
    assert all(body in questions[-1] for body in replies[1]["files"].values())
    assert all(body not in questions[-1] for v in (0, 2, 3) for body in replies[v]["files"].values())
    outcomes = [rng.choice(("pass", "fail", "unmeasured", "disagreement")) for _ in d.ARMS]
    with patch.object(d._divide_grade, "measure", side_effect=[{"status": r} for r in outcomes]) as measure:
        result = d.report(task, path)
    assert result["measured"] == set(outcomes).issubset({"pass", "fail"})
    assert result["total_tokens"] == sum(row["tokens"] for row in replies)
    assert "private" not in d._json(result) and "private" not in d.text(result)
    for i, (label, slots) in enumerate(d.ARMS.items()):
        selected = [replies[d.SLOTS.index(k)] for k in slots]
        assert result["arms"][label]["tokens"] == sum(r["tokens"] for r in selected)
        assert measure.call_args_list[i].args[1] == {k: v for r in selected for k, v in r["files"].items()}
    with patch.object(d, "_invoke", side_effect=AssertionError("overwrote a panel")):
        try:
            d.collect(task, Path(__file__), path)
        except FileExistsError:
            pass
        else:
            raise AssertionError("reused a panel")
    _partial(task, path, replies, rng)
    _faults(task, path, rng)


def _partial(task: d.TaskContent, path: Path, replies: list[d.Row], rng: Random) -> None:
    cases = [(("pass", "pass", "unmeasured", "pass"), True),
             (("unmeasured", "pass", "pass", "pass"), True),
             (("fail", "disagreement", "pass", "pass"), None),
             (("fail", "fail", "pass", "unmeasured"), False)]
    for states, expected in rng.sample(cases, len(cases)):
        with patch.object(d._divide_grade, "measure", side_effect=[{"status": r} for r in states]):
            panel = d.report(task, path)
        assert not panel["measured"] and panel["any_solo_pass"] is expected
    partial = path.with_name(path.name + "-partial")
    with patch.object(d, "_invoke", side_effect=[*replies[:-1], ValueError("private")]):
        try:
            d.collect(task, Path(__file__), partial)
        except d.CollectionError as exc:
            assert str(exc) == "handoff"
        else:
            raise AssertionError("accepted a failed call")
    assert not (partial / "handoff.json").exists()
    assert all((path / f"{k}.json").read_bytes() == (partial / f"{k}.json").read_bytes() for k in d.SLOTS[:-1])


def _faults(task: d.TaskContent, path: Path, rng: Random) -> None:
    record = path / "left.json"
    saved = record.read_bytes()
    producer = json.loads(saved)
    reply = producer["reply"]
    changed = {**reply, "files": dict.fromkeys(reply["files"], "changed")}
    altered = dict(reply=changed, metadata=d._reply(task, "left", d.prompt(task, "left", None), changed))
    faults = [b"{}", b"[]", b'{"reply":{},"reply":{}}', b"x" * (d.LIMIT + 1), d._json(altered).encode()]
    for adjustment in ({"files": {}}, {"model": "different"}, {"tokens": True}, {"tokens": -3}, {"files": {"../alien": "no"}}):
        faults.append(d._json(dict(producer, reply={**reply, **adjustment})).encode())
    for bad in rng.sample(faults, len(faults)):
        record.write_bytes(bad)
        with patch.object(d._divide_grade, "measure", side_effect=AssertionError("graded a corrupt panel")):
            try:
                d.report(task, path)
            except ValueError:
                pass
            else:
                raise AssertionError("accepted a changed receipt")
    record.write_bytes(saved)
    record.rename(path / "missing")
    try:
        d._panel(task, path)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("accepted a missing producer")


def run(root: Path) -> None:
    root.mkdir(exist_ok=True, parents=True)
    for seed in (20261228, 20261229, 20261230):
        rng = Random(seed)
        for task in d._divide_grade.TASKS:
            _run(task, root / f"{seed}-{task.name}", rng)
