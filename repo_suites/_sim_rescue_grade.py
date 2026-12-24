from __future__ import annotations

import json
import random
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import rescue_grade as grade
from .spec import TaskContent

SEEDS = (23, 117, 1701, 20261223)


def _candidates(root: Path, c: TaskContent, rng: random.Random) -> None:
    a, b = grade.paths(c)
    valid = {a: "source\n", b: "\u2603" * rng.randint(1, 40)}
    record = {"note": "", "files": valid}
    path = root / "candidate.json"
    path.write_text(json.dumps(record), encoding="utf8")
    assert grade.candidate(c, path) == valid
    link = root / "link"
    link.symlink_to(path)
    cases = [b'{"note":"","note":"","files":{}}', b"\xff", b" " * (grade.MAX_JSON + 1),
             json.dumps({**record, "extra": ""}).encode(), json.dumps({**record, "note": "a" * 1201}).encode()]
    for bad in ({a: "source"}, {a: "", b: "source"}, {a: 1, b: "source"}, {a: "x", b: "\u2603" * 6667},
                {"../" + a: "source", b: "data"}, {"/" + a: "source", b: "data"}, {a: "x", "tests/test.py": "y"}):
        cases.append(json.dumps({"note": "", "files": bad}).encode())
    rng.shuffle(cases)
    for index, raw in enumerate([json.dumps(record).encode(), *cases]):
        path.write_bytes(raw)
        try:
            grade.candidate(c, path if index else link)
        except ValueError:
            continue
        raise AssertionError((c.name, index))


def _checks(c: TaskContent, rng: random.Random) -> None:
    summary = "...\nRan 3 tests in 0.014s\n\n"
    passed = summary + "OK\n"
    failed = "FAIL: test_a (module.Suite.test_a)\n" + summary + "FAILED (failures=1)\n"
    cases = [(0, passed, "pass"), (1, failed, "fail"), (0, failed, "unmeasured"),
             (1, passed, "unmeasured"), (0, "OK\n", "unmeasured"), (0, passed * 2, "unmeasured"),
             (0, passed.replace("3 tests", "0 tests"), "unmeasured"), (124, passed, "timeout"),
             (0, passed.replace("3 tests", "2 tests"), "unmeasured"), (137, failed, "unmeasured"),
             (125, passed, "unmeasured"), (0, "", "unmeasured"), (-1, passed, "unmeasured")]
    rng.shuffle(cases)
    for code, text, expected in cases:
        result = grade._result(c.checks[0], {"test_a", "test_b", "test_c"}, code, text)
        assert result["status"] == expected, (c.name, code, expected)
        assert result["exit"] == code


def _probe(rng: random.Random) -> None:
    for step in range(32):
        statuses = rng.choice(("RC", "RC?", "RCF?"))
        vector = "".join(rng.choice(statuses) for _ in grade.PROBES)
        code = rng.choice((0, 0, 0, 1, 124))
        result = grade._diagnostic(code, vector)
        failures = [grade.PROBES[i] for i, char in enumerate(vector) if not code and char == "F"]
        assert result["accepted_noncanonical"] == failures
        assert result["status"] == ("fail" if failures else "unmeasured" if code or "?" in vector else "pass"), step
    assert grade._diagnostic(0, "F")["status"] == "unmeasured"
    assert grade._diagnostic(0, "F" + "R" * (len(grade.PROBES) - 1))["accepted_noncanonical"] == ["empty_sha256_suffix"]


def _self_frames(seed: int) -> None:
    rng = random.Random(seed)
    names = ["self_empty", "self_one"]
    assert grade.PROBES[-2:] == names and len(grade.PROBES) == 13
    prefix = "R" * 11
    combinations = [left + right for left in "CRF?" for right in "CRF?"]
    rng.shuffle(combinations)
    for suffix in combinations:
        result = grade._diagnostic(0, prefix + suffix)
        own = result["self_frames"]
        for code, group in (("C", "canonical"), ("F", "drifted"), ("R", "rejected"), ("?", "unmeasured")):
            assert own[group] == [names[i] for i in range(2) if suffix[i] == code], (seed, suffix)
        assert result["accepted"] == sum(token in "CF" for token in suffix)
        assert result["accepted"] + result["rejected"] + result["unmeasured"] == result["probes"]
        assert result["status"] == ("fail" if "F" in suffix else "unmeasured" if "?" in suffix else "pass")
        expected = "pass" if suffix == "CC" else "unmeasured" if set(suffix) <= {"C", "?"} else "fail"
        assert own["status"] == expected, (seed, suffix)
    for outside in ("F", "?"):
        result = grade._diagnostic(0, outside + prefix[1:] + "CC")
        assert result["self_frames"]["status"] == "pass"
        assert result["status"] == ("fail" if outside == "F" else "unmeasured")
    malformed = [(0, ""), (0, prefix), (0, prefix + "CX"), (0, prefix + "CCC"), (124, prefix + "CC")]
    for code, raw in malformed:
        result = grade._diagnostic(code, raw)
        assert result["status"] == result["self_frames"]["status"] == "unmeasured"
        assert result["self_frames"]["unmeasured"] == names and result["unmeasured"] == len(grade.PROBES)
        assert result["accepted"] == result["rejected"] == 0
    fake = [(0, f"...\nRan {count} tests in 0.01s\n\nOK\n") for count in (8, 2)]
    with patch.object(grade, "_run", side_effect=[*fake, (0, prefix + "RR")]) as run:
        scored = grade.grade(grade.TASKS[grade.WIRE], {})
    assert run.call_count == 3 and scored["passed"] is True
    assert scored["diagnostic"]["status"] == "pass" and scored["diagnostic"]["accepted"] == 0
    assert scored["diagnostic"]["self_frames"]["status"] == "fail"


def _acceptance_drift(seed: int) -> None:
    rng = random.Random(seed)
    task = grade.TASKS["service-id-partition"]
    ids, unit = task.checks
    assert (ids.name, unit.name) == ("ids", "unit")
    good = (0, ".....\nRan 5 tests in 0.012s\n\nOK\n")
    smoke = (0, ".\nRan 1 test in 0.001s\n\nOK\n")
    rejected = (1, "FAIL: test_full_bursts (suite)\nRan 5 tests in 0.01s\n\nFAILED (failures=1)\n")
    smoke_fail = (1, "ERROR: test_two_services (suite)\nRan 1 test in 0.01s\n\nFAILED (errors=1)\n")
    faults = [
        (good, smoke, True, True, False),
        (rejected, smoke, False, True, True),
        (rejected, smoke_fail, False, False, False),
        (rejected, (124, ""), None, None, None),
        (rejected, (125, ""), None, None, None),
        ((-1, ""), smoke, None, True, None),
        ((0, good[1] * 2), smoke, None, True, None),
        ((0, good[1].replace("5 tests", "2 tests")), smoke, None, True, None),
        ((124, rejected[1]), smoke, None, True, None),
    ]
    rng.shuffle(faults)
    for index, (hidden, visible, score, smoke_pass, drift) in enumerate(faults):
        with patch.object(grade, "_run", side_effect=[hidden, visible]) as run:
            result = grade.grade(task, {})
        assert run.call_count == 2 and result["diagnostic"] is None
        assert result["passed"] is score, (seed, index)
        checks = result["checks"]
        assert [row["check"] for row in checks] == ["ids", "unit"]
        before = json.dumps(checks)
        rng.shuffle(checks)
        data = result["attribution"]
        assert data == grade._attribution(checks) and data["smoke_pass"] is smoke_pass
        assert data["acceptance_drift"] is drift, (seed, index)
        assert json.dumps(sorted(checks, key=lambda row: row["check"])) == before
        assert data["failed_tests"].get("ids") == (["test_full_bursts"] if hidden == rejected else None)
        assert data["failed_tests"].get("unit") == (["test_two_services"] if visible == smoke_fail else None)
        assert data["timeout"] == [row["check"] for row in checks if row["exit"] == 124]
        assert data["unmeasured"] == [row["check"] for row in checks if row["status"] == "unmeasured"]
        missing = [row["check"] for row in checks if row["exit"] in (-1, 125) or hidden[1] == good[1] * 2
                   and row["check"] == "ids"]
        assert data["missing_or_ambiguous_summary"] == missing, (seed, index)


def _cli(args: list[str], responses: list[tuple[int, str] | OSError], expected: int) -> str:
    output, errors = StringIO(), StringIO()
    with patch.object(grade, "_run", side_effect=responses) as run, redirect_stdout(output), redirect_stderr(errors):
        try:
            code = grade.main(args)
        except SystemExit as exc:
            assert expected == exc.code == 2 and not output.getvalue() and "error:" in errors.getvalue()
        else:
            assert expected == code and expected in (0, 1) and not errors.getvalue()
            assert output.getvalue().count("\n") == 1
    assert run.call_count == len(responses)
    return output.getvalue()


def _candidate_exits(path: Path, rng: random.Random) -> None:
    task = grade.WIRE
    source = rng.randbytes(20).hex()
    files = {name: source for name in grade.paths(grade.TASKS[task])}
    path.write_text(json.dumps(dict(note=source, files=files)), encoding="utf8")
    good = (0, "...\nRan 8 tests in 0.01s\n\nOK\n")
    rejected = (1, "FAIL: test_round_trip (suite)\nRan 8 tests in 0.01s\n\nFAILED (failures=1)\n")
    smoke = (0, "..\nRan 2 tests in 0.01s\n\nOK\n")
    probe = (0, "F" + "C" * (len(grade.PROBES) - 1))
    cases = [(good, True, 0, 0), (rejected, False, 0, 1), ((124, ""), None, 1, 1), ((0, ""), None, 1, 1)]
    rng.shuffle(cases)
    args = [task, str(path)]
    for hidden, passed, default, required in cases:
        normal = _cli(args, [hidden, smoke, probe], default)
        strict = args.copy()
        strict.insert(rng.randrange(3), "--require-pass")
        assert _cli(strict, [hidden, smoke, probe], required) == normal
        row = json.loads(normal)
        assert row["passed"] is passed and row["diagnostic"]["status"] == "fail"
        assert row["task"] == task and source not in normal
    for options in ([], ["--require-pass"]):
        assert not _cli([*args, *options], [OSError("runner unavailable")], 2)
    path.write_text("{}", encoding="utf8")
    for options in ([], ["--require-pass"]):
        assert not _cli([*args, *options], [], 2)
    assert not _cli([task, "--require-pass"], [], 2)
    assert not _cli([*args, "--controls"], [], 2)


def _control_exits(rng: random.Random) -> None:
    task = "service-id-partition"
    good = (0, "...\nRan 5 tests in 0.01s\n\nOK\n")
    rejected = (1, "FAIL: test_full_bursts (suite)\nRan 5 tests in 0.01s\n\nFAILED (failures=1)\n")
    smoke = (0, ".\nRan 1 test in 0.01s\n\nOK\n")
    cases = [(rejected, False, 0), (good, True, 1), ((124, ""), None, 1)]
    rng.shuffle(cases)
    for seed_result, seed_pass, expected in cases:
        body = _cli([task, "--controls"], [good, smoke, good, smoke, seed_result, smoke,
                                           rejected, smoke, rejected, smoke], expected)
        row = json.loads(body)
        assert row["passed"] is (expected == 0) and row["controls"]["seed"]["passed"] is seed_pass
    assert not _cli([task, "--controls", "--require-pass"], [], 2)
    assert not _cli(["--require-pass", task, "--controls"], [], 2)


def simulate(root: Path) -> None:
    assert len(grade.TASKS) == len(grade.NAMES) == 6
    for seed in SEEDS:
        rng = random.Random(seed)
        _probe(rng)
        _self_frames(seed)
        _acceptance_drift(seed)
        for c in grade.TASKS.values():
            folder = root / str(seed) / c.name
            folder.mkdir(parents=True)
            _candidates(folder, c, rng)
            if c.name == grade.WIRE:
                _candidate_exits(folder / "gate.json", random.Random(seed))
                _control_exits(random.Random(seed))
            _checks(c, rng)
            cmd = grade._command(folder, "simulation", c.checks[0].argv)
            for item in (grade.IMAGE, "--network=none", "--pull=never", "--read-only", "--cap-drop=ALL",
                         "--user=65534:65534", f"{folder}:/task:ro"):
                assert item in cmd, (seed, item)
            assert cmd[-len(c.checks[0].argv):] == list(c.checks[0].argv)
