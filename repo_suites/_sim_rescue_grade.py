from __future__ import annotations

import json
import random
from pathlib import Path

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


def simulate(root: Path) -> None:
    assert len(grade.TASKS) == len(grade.NAMES) == 6
    for seed in SEEDS:
        rng = random.Random(seed)
        _probe(rng)
        for c in grade.TASKS.values():
            folder = root / str(seed) / c.name
            folder.mkdir(parents=True)
            _candidates(folder, c, rng)
            _checks(c, rng)
            cmd = grade._command(folder, "simulation", c.checks[0].argv)
            for item in (grade.IMAGE, "--network=none", "--pull=never", "--read-only", "--cap-drop=ALL",
                         "--user=65534:65534", f"{folder}:/task:ro"):
                assert item in cmd, (seed, item)
            assert cmd[-len(c.checks[0].argv):] == list(c.checks[0].argv)
