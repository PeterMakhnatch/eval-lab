from __future__ import annotations

import json
import random
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import rescue
from .spec import TaskContent

SEEDS = (2026122302, 2026122303)
SOLO_SHA256 = "ff70ab1384c3996dfcf8d9f9e4b82c4047ecaee94080236181253d4ce83f7a04"


def _controls(c: TaskContent, root: Path, rng: random.Random) -> None:
    first, second = rescue.paths(c)
    caller, reader = c.seats
    saved, answer = root / "author", root / "answer"
    lost, downstream = rescue.prep(c, "lost")
    assert downstream == [second] and rescue.prep(c, "author")[1] == [first]
    assert rescue.prep(c, "solo")[1] == [first, second]
    for control in rng.sample([c.gold_files, c.alt_gold_files], 2):
        note = rng.randbytes(16).hex()
        prior = {"note": note, "files": dict(control[caller])}
        side = {"note": "", "files": dict(control[reader])}
        combined = {"note": "", "files": {**control[caller], **control[reader]}}
        raw = {saved: json.dumps(prior), answer: json.dumps(side)}
        with patch.object(rescue, "_read", side_effect=raw.__getitem__) as read:
            assert rescue._output(c, "lost", saved, None) == lost
            read.assert_not_called()
            assert json.loads(rescue._output(c, "author", None, saved)) == prior
            assert rescue.prep(c, "lost", prior)[0] == lost and note not in lost
            contract = lost + "\nFinal contract note:\n" + json.dumps(note)
            assert rescue._output(c, "rescue", saved, None) == contract
            assert rescue._output(c, "team", saved, None) == contract + "\nSynchronized teammate commit:\n" + json.dumps(control[caller])
            for arm in rng.sample(["team", "lost", "rescue"], 3):
                candidate = json.loads(rescue._output(c, arm, saved, answer))
                assert candidate == combined and candidate["files"][first] == prior["files"][first]
            raw[answer] = json.dumps(combined)
            assert json.loads(rescue._output(c, "solo", None, answer)) == combined
            assert raw[saved] == json.dumps(prior)


def _faults(c: TaskContent, rng: random.Random) -> None:
    target = rescue.paths(c)[:1]
    first, second = rescue.paths(c)
    normal = {"note": "contract", "files": {first: "pass"}}
    invalid = [
        {}, {**normal, "extra": 1}, {**normal, "note": " "}, {**normal, "note": "a" * (rescue.MAX_NOTE + 1)},
        {**normal, "note": 1}, {**normal, "files": {}}, {**normal, "files": [first]},
        {**normal, "files": {first: "pass", second: "pass"}},
    ]
    for path in ("/" + first, "../" + first, first + "/..", second, "tests/main.py", ".git/config"):
        invalid.append({**normal, "files": {path: "pass"}})
    for source in (None, "", 1, "é" * (rescue.MAX_SOURCE // 2 + 1), chr(0xD800)):
        invalid.append({**normal, "files": {first: source}})
    cases = [json.dumps(item) for item in invalid]
    cases.extend([" " * (rescue.MAX_BYTES + 1), "[" * 2048 + "]" * 2048, "not JSON",
                  '{"note":"a","note":"b","files":' + json.dumps(normal["files"]) + "}",
                  '{"note":"a","files":{"' + first + '":"oops","' + first + '":"pass"}}'])
    for raw in rng.sample(cases, len(cases)):
        try:
            rescue.unpack(raw, target, "author")
        except ValueError:
            continue
        raise AssertionError((c.name, "accepted invalid submission"))
    fence = chr(96) * 3
    assert rescue.unpack(fence + "json\n" + json.dumps(normal) + "\n" + fence, target, "author") == normal


def _cli(c: TaskContent) -> None:
    solo = StringIO()
    with redirect_stdout(solo):
        assert rescue.main([c.name, "solo"]) == 0
    assert sha256(solo.getvalue().encode()).hexdigest() == SOLO_SHA256
    for args in (["team"], ["rescue"], ["lost", "--answer", "reply"], ["solo", "--author", "input"],
                 ["matched"], ["matched", "--author", "input", "--answer", "reply"],
                 ["lost", "--verify-prompts", "a", "b"]):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(StringIO()), patch.object(rescue, "_read") as read:
            try:
                rescue.main([c.name, *args])
            except SystemExit as exc:
                assert exc.code == 2 and not output.getvalue()
                read.assert_not_called()
            else:
                raise AssertionError(args)


def _matched(c: TaskContent, root: Path, rng: random.Random) -> None:
    first, second = rescue.paths(c)
    source, marker = rng.randbytes(16).hex(), rng.randbytes(16).hex()
    author = {"note": marker + '\n"Å"\nSynchronized teammate commit:\n', "files": {first: source}}
    lost, _ = rescue.prep(c, "lost")
    suffix = "\nFinal contract note:\n" + json.dumps(author["note"])
    restored = lost + suffix
    saved = [root / "lost", root / "rescue"]
    receipt = rescue.matched(c, author)
    assert receipt == {"task": c.name, "saved_prompts_verified": False,
                       "shared_bytes": len(lost.encode()), "added_bytes": len(suffix.encode()),
                       "lost_sha256": sha256(lost.encode()).hexdigest(),
                       "rescue_sha256": sha256(restored.encode()).hexdigest(),
                       "note_suffix_sha256": sha256(suffix.encode()).hexdigest()}
    assert rescue.matched(c, {**author, "files": {first: "changed"}}) == receipt
    changed = rescue.matched(c, {**author, "note": "different"})
    assert changed["lost_sha256"] == receipt["lost_sha256"] and changed["rescue_sha256"] != receipt["rescue_sha256"]
    raw = {root / "author": json.dumps(author), saved[0]: lost, saved[1]: restored}
    args = [c.name, "matched", "--author", str(root / "author"), "--verify-prompts", *map(str, saved)]
    output = StringIO()
    with patch.object(rescue, "_read", side_effect=raw.__getitem__), redirect_stdout(output):
        assert rescue.main(args) == 0
    assert source not in output.getvalue() and marker not in output.getvalue()
    assert json.loads(output.getvalue()) == {**receipt, "saved_prompts_verified": True}
    faults = [(restored, lost), (lost, restored + source), (lost, restored + "\n"), (lost, lost),
              (lost + source, lost + source + suffix), (lost, restored.replace(marker, "other"))]
    rng.shuffle(faults)
    for index, (left, right) in enumerate(faults):
        raw[saved[0]], raw[saved[1]] = left, right
        output, error = StringIO(), StringIO()
        with patch.object(rescue, "_read", side_effect=raw.__getitem__), redirect_stdout(output), redirect_stderr(error):
            try:
                rescue.main(args)
            except SystemExit as exc:
                assert exc.code == 2 and not output.getvalue()
                assert source not in error.getvalue() and marker not in error.getvalue()
            else:
                raise AssertionError((c.name, index))
    for bad in ((restored + source, [second]), (restored, [first]), (restored + "\n", [second])):
        with patch.object(rescue, "prep", side_effect=[(lost, [second]), bad]):
            try:
                rescue.matched(c, author)
            except ValueError:
                continue
            raise AssertionError((c.name, "prompt construction drift"))


def simulate(root: Path) -> None:
    assert set(rescue.TASKS) == set(rescue.NAMES) and len(rescue.TASKS) == 6
    _cli(rescue.TASKS["ledger-wire-agreement"])
    for seed in SEEDS:
        rng = random.Random(seed)
        for task in rng.sample(list(rescue.TASKS.values()), len(rescue.TASKS)):
            _controls(task, root, rng)
            _faults(task, rng)
            _matched(task, root, random.Random(seed))
