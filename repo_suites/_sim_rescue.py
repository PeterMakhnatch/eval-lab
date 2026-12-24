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
                 ["lost", "--verify-prompts", "a", "b"], ["lost", "--verify-candidates", "a", "b"],
                 ["matched", "--verify-candidates", "a", "b"]):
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
                       "note_characters": len(author["note"]), "note_within_limit": True,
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
    digest = sha256(raw[root / "author"].encode()).hexdigest()
    assert json.loads(output.getvalue()) == dict(receipt, saved_prompts_verified=True,
                                                author_answer_sha256=digest, author_answer_verified=False)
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


def _candidate_cli(args: list[str], markers: list[str], expected: rescue.Submission | None) -> None:
    if expected is not None:
        digest = sha256(Path(args[args.index("--author") + 1]).read_bytes()).hexdigest()
        expected = dict(expected, author_answer_sha256=digest, author_answer_verified="--expect-author-sha256" in args)
    output, error = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(error):
        try:
            code = rescue.main(args)
        except SystemExit as exc:
            assert expected is None and exc.code == 2 and not output.getvalue()
        else:
            assert code == 0 and expected is not None and json.loads(output.getvalue()) == expected
    assert all(marker not in output.getvalue() + error.getvalue() for marker in markers)


def _digest(files: dict[str, str]) -> str:
    return sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def _bound_candidates(c: TaskContent, root: Path, rng: random.Random) -> None:
    root.mkdir(parents=True, exist_ok=True)
    first, second = rescue.paths(c)
    markers = [rng.randbytes(16).hex() for _ in range(4)]
    note, source, left, right = markers
    submitted = {first: f'raise AssertionError("{source} Å")\n'}
    author = {"note": note, "files": submitted}
    prior = root / "author.json"
    prior.write_text(json.dumps(author), encoding="utf-8")
    paths, saved = [root / "lost.json", root / "rescue.json"], [root / "lost", root / "rescue"]
    for arm, receiver, path, prompt in zip(("lost", "rescue"), (left, right), paths, saved, strict=True):
        answer = root / "answer.json"
        answer.write_text(json.dumps({"note": "", "files": {second: receiver}}), encoding="utf-8")
        path.write_text(rescue._output(c, arm, prior, answer), encoding="utf-8")
        prompt.write_text(rescue.prep(c, arm, author)[0], encoding="utf-8")
    prompt_only = rescue.matched(c, author)
    replacement = {first: submitted[first].rstrip()}
    altered = {**author, "files": replacement}
    assert rescue.matched(c, altered) == prompt_only
    expected = dict(prompt_only, saved_candidates_verified=True, author_files_sha256=_digest(submitted),
                    lost_candidate_sha256=_digest({**submitted, second: left}),
                    rescue_candidate_sha256=_digest({**submitted, second: right}))
    args = [c.name, "matched", "--author", str(prior), "--verify-candidates", *map(str, paths)]
    assert rescue.matched(c, author, candidates=paths) == expected
    _candidate_cli(args, markers, expected)
    both = [*args, "--verify-prompts", *map(str, saved)]
    _candidate_cli(both, markers, dict(expected, saved_prompts_verified=True))
    saved[1].write_text("wrong " + note, encoding="utf-8")
    _candidate_cli(both, markers, None)
    paths[1].write_text(json.dumps({"note": "", "files": {second: left, **submitted}}), encoding="utf-8")
    _candidate_cli(args, markers, dict(expected, rescue_candidate_sha256=expected["lost_candidate_sha256"]))
    for invalid in ([], paths[:1], paths + paths[:1]):
        try:
            rescue.matched(c, author, candidates=invalid)
        except ValueError:
            continue
        raise AssertionError((c.name, "candidate count"))
    prior.write_text(json.dumps(altered), encoding="utf-8")
    _candidate_cli(args, markers, None)
    updated = {**replacement, second: left}
    for path in paths:
        path.write_text(json.dumps({"note": "", "files": updated}), encoding="utf-8")
    _candidate_cli(args, markers, dict(expected, author_files_sha256=_digest(replacement),
                                      lost_candidate_sha256=_digest(updated), rescue_candidate_sha256=_digest(updated)))
    prior.write_text(json.dumps(author), encoding="utf-8")
    for path in paths:
        path.write_text(json.dumps({"note": "", "files": {**submitted, second: left}}), encoding="utf-8")
    faults = [json.dumps({"note": "", "files": files}) for files in
              (updated, submitted, {second: right},
               {**submitted, second: ""}, {**submitted, second: right, "extra.py": left})]
    faults.extend([source + "{", '{"files":{}, "files":{}, "note":""}'])
    for i in rng.sample([0, 1], 2):
        good = paths[i].read_bytes()
        for raw in rng.sample(faults, len(faults)):
            paths[i].write_text(raw, encoding="utf-8")
            _candidate_cli(args, markers, None)
        paths[i].write_bytes(good)
        missing = [*args]
        missing[-2 + i] = str(root / "missing.json")
        _candidate_cli(missing, markers, None)


def _pinned_notes(c: TaskContent, root: Path, rng: random.Random) -> None:
    root.mkdir(parents=True, exist_ok=True)
    first, second = rescue.paths(c)
    markers = [rng.randbytes(16).hex() for _ in range(5)]
    a, b, source, left, right = markers
    author = {"note": a + " Å", "files": {first: source}}
    donor = {"note": b + " Å", "files": {first: rng.randbytes(16).hex()}}
    original = (json.dumps(author, indent=2, ensure_ascii=False) + "\n").replace("\n", "\r\n").encode()
    path = root / "author.json"
    path.write_bytes(original)
    anchor = sha256(original).hexdigest()
    prompts = [root / "lost", root / "rescue"]
    candidates = [root / "lost.json", root / "rescue.json"]
    args = [c.name, "matched", "--author", str(path), "--verify-prompts", *map(str, prompts),
            "--verify-candidates", *map(str, candidates)]
    flag = "--expect-author-sha256"
    pinned = [*args, flag, anchor]
    for arm, reply, prompt, candidate in zip(("lost", "rescue"), (left, right), prompts, candidates, strict=True):
        prompt.write_bytes(rescue.prep(c, arm, author)[0].encode())
        candidate.write_bytes(json.dumps(dict(note="", files={first: source, second: reply})).encode())
    base = rescue.matched(c, author, prompts, candidates)
    for arm in rescue.ARMS:
        extra = ["--author", str(path)] if arm in ("team", "rescue") else []
        with patch.object(rescue, "_read", side_effect=AssertionError):
            _candidate_cli([c.name, arm, *extra, flag, anchor], markers, None)
    for digest in (anchor, anchor.upper()):
        with patch.object(rescue, "_read", wraps=rescue._read) as read:
            _candidate_cli([*args, flag, digest], markers, base)
            assert [call.args[0] for call in read.call_args_list] == [path, *prompts]
    malformed = ["", anchor[1:], anchor + "0", "x" + anchor[1:], " " + anchor[1:], anchor + "\n", "０" * 64]
    for digest in rng.sample(malformed, len(malformed)):
        with patch.object(rescue, "_read", side_effect=AssertionError):
            _candidate_cli([*args, flag, digest], markers, None)
    _candidate_cli([*pinned, flag, anchor], markers, None)
    for altered in (original.replace(b"\r\n", b"\n"), original + b" ", json.dumps(author).encode()):
        assert json.loads(altered) == author and altered != original
        path.write_bytes(altered)
        _candidate_cli(args, markers, base)
        _candidate_cli(pinned, markers + [anchor, sha256(altered).hexdigest()], None)
    mixed = dict(note=donor["note"], files=author["files"])
    substituted = original.replace(a.encode(), b.encode())
    assert original.count(a.encode()) == 1 and json.loads(substituted) == mixed and len(substituted) == len(original)
    path.write_bytes(substituted)
    prompts[1].write_bytes(rescue.prep(c, "rescue", mixed)[0].encode())
    unpinned = rescue.matched(c, mixed, prompts, candidates)
    assert unpinned["rescue_sha256"] != base["rescue_sha256"]
    assert all(unpinned[k] == base[k] for k in ("lost_sha256", "lost_candidate_sha256", "rescue_candidate_sha256"))
    _candidate_cli(args, markers, unpinned)
    _candidate_cli(pinned, markers + [anchor], None)
    for invalid in (b"\xff", original.ljust(rescue.MAX_BYTES + 1), b"{"):
        path.write_bytes(invalid)
        _candidate_cli([*args, flag, sha256(invalid).hexdigest()], markers, None)


def _note_boundaries(c: TaskContent, root: Path, rng: random.Random) -> None:
    root.mkdir(parents=True, exist_ok=True)
    first = rescue.paths(c)[0]
    path = root / "author.json"
    source = rng.randbytes(16).hex()
    assert "Keep the note under 600 characters." in rescue.prep(c, "author")[0]
    for length in rng.sample([1, 599, 600, 601, 616, 1200, 1201], 7):
        note = "Å" * length
        author = {"note": note, "files": {first: source}}
        path.write_text(json.dumps(author), encoding="utf-8")
        original = path.read_bytes()
        for legacy in (False, True):
            allowed = length <= 1200 if legacy else length < 600
            args = [c.name, "matched", "--author", str(path)] + (["--legacy-note"] if legacy else [])
            pinned = [*args, "--expect-author-sha256", sha256(original).hexdigest()]
            if allowed:
                receipt = rescue.matched(c, author, legacy_note=legacy)
                assert receipt["note_characters"] == length and receipt["note_within_limit"] is (length < 600)
                assert json.loads(rescue._output(c, "author", None, path, legacy_note=legacy)) == author
                assert json.dumps(note) in rescue.prep(c, "team", author, legacy_note=legacy)[0]
                assert rescue._output(c, "rescue", path, None, legacy_note=legacy).endswith(json.dumps(note))
                _candidate_cli(args, [source, note], receipt)
                _candidate_cli(pinned, [source, note], receipt)
            else:
                _candidate_cli(pinned, [source, note], None)
                _candidate_cli(args, [source, note], None)
                for arm in ("author", "rescue", "team", "matched"):
                    try:
                        if arm == "author":
                            rescue._output(c, arm, None, path, legacy_note=legacy)
                        elif arm == "matched":
                            rescue.matched(c, author, legacy_note=legacy)
                        else:
                            rescue.prep(c, arm, author, legacy_note=legacy)
                    except ValueError:
                        continue
                    raise AssertionError((arm, length, legacy))
            assert path.read_bytes() == original


def simulate(root: Path) -> None:
    assert set(rescue.TASKS) == set(rescue.NAMES) and len(rescue.TASKS) == 6
    _cli(rescue.TASKS["ledger-wire-agreement"])
    for seed in SEEDS:
        rng = random.Random(seed)
        for task in rng.sample(list(rescue.TASKS.values()), len(rescue.TASKS)):
            _controls(task, root, rng)
            _faults(task, rng)
            _matched(task, root, random.Random(seed))
            _note_boundaries(task, root / "notes", random.Random(seed))
            _pinned_notes(task, root / "pinned", random.Random(seed))
            _bound_candidates(task, root / f"binding-{seed}-{task.name}", random.Random(seed))
