from __future__ import annotations

import argparse
import json
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from typing import Any

from tidegauge import _cooper_checks
from tidegauge.commands import cooperbench as cb

Row = dict[str, Any]
PRIVATE = "private_check_output"
BASE = "Reset to base: " + "c" * 40 + "\n"
ROOT = "/workspace/repo"
GO = "Running Go tests...\nok  \texample.com/unit\t0.003s\nok  \texample.com/unused\t0.002s [no tests to run]\n"
JEST = f"PASS Web src/{PRIVATE}.test.tsx\n  ✓ works (1 ms)\nTest Suites: 1 passed, 1 total\nTests: 1 passed, 1 total\n"
CARGO = "     Running src/tests.rs (target/debug/deps/tests-52a2759a859b1a53)\n"
TYPST = CARGO + "2 passed, 0 failed, 3 skipped\n" + CARGO + "1 passed, 0 failed, 4 skipped\n"


def _session(names: list[str], skip: bool = False, root: str = ROOT) -> str:
    total = len(names) + int(skip)
    assert 1 <= len(names) <= 8
    lines = ["============================= test session starts ==============================",
             "platform linux -- Python 3.11.14, pytest-9.0.2, pluggy-1.6.0 -- /usr/local/bin/python3",
             f"rootdir: {root}", f"collecting ... collected {total} item" + ("s" if total > 1 else "")]
    for index, name in enumerate(names, 1):
        lines.append(f"tests/test_{PRIVATE}.py::test_{name} PASSED [{100 * index // total:3}%]")
    if skip:
        lines.append(f"tests/test_{PRIVATE}.py::test_unused SKIPPED ({PRIVATE}) [100%]")
    counts = f"{len(names)} passed" + (", 1 skipped" if skip else "")
    lines.append(f"========================= {counts} in 0.21s =========================")
    return "\n".join(lines) + "\n"


def _case(run: Path, task: int, a: str, b: str | None, reports: tuple[int, int], method: str = "merged") -> str:
    from tidegauge._sim_cooperbench import _record, _write

    key = f"sample_task/{task}/f1_f3"
    path = run / "coop" / key
    path.mkdir(parents=True)
    record = _record(task, method, [1, 3])
    if method != "failed":
        for i, (log, value) in enumerate(zip((a, b), reports, strict=True), 1):
            feature = record[f"feature{i}"]
            feature["tests_passed"] = value
            if log is None:
                del feature["test_output"]
            else:
                feature["test_output"] = log
    _write(path / "eval.json", record)
    return key


def _call(*args: str | Path, code: int, human: bool = False) -> str:
    parser = argparse.ArgumentParser()
    cb.configure(parser)
    options = [str(v) for v in args] + ([] if human else ["--json"])
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        actual = cb.run(parser.parse_args(options))
    assert actual == code, (actual, code)
    for output in (stdout.getvalue(), stderr.getvalue()):
        hidden = (PRIVATE, ROOT, "/workspace/other", "example.com/", "test_unused", "private-grade-do-not-copy")
        assert not any(marker in output for marker in hidden)
        assert not any(str(arg) in output for arg in args if isinstance(arg, Path))
    assert stdout.getvalue()
    return stdout.getvalue()


def _records(run: Row, n: int, unknown: int, mismatches: int) -> dict[str, Row]:
    checks = run["checks"]
    assert checks["eligible"] == n == run["outcomes"]["pass"] == len(checks["records"])
    assert checks["measured"] == n - unknown and checks["unknown"] == unknown
    assert checks["count_mismatches"] == mismatches
    rows = {item["case_id"]: item for item in checks["records"]}
    assert len(rows) == n and sum(v["status"] == "unknown" for v in rows.values()) == unknown
    for item in rows.values():
        if item["status"] == "unknown":
            assert item["reason"]
        else:
            assert item["status"] == "measured" and len(item["suites"]) == 2
            for suite in item["suites"]:
                assert suite["passed"] == sum(suite["sessions"]) > 0
    return rows


def _valid(rng: Random, root: Path, task: int) -> None:
    common = [f"same_{i}" for i in range(rng.randint(1, 4))]
    one, two = rng.sample(("alpha", "beta", "gamma"), 2)
    n = len(common)
    first = BASE + _session([one, *common], True)
    first = first.replace("PASSED", "\x1b[32mPASSED\x1b[0m").replace("\n", "\r\n")
    second = BASE + _session([*reversed(common), two, "third"], True)
    same = _case(root, task, first, second, (n + 1, n + 2))
    other = BASE + _session([one, *common], True, root="/workspace/other")
    split = _case(root, task + 1, first, other, (n + 1, n + 1), "lead")
    tools = {}
    for i, (runner, log, counts, skip, empty) in enumerate((
        ("go_packages", GO, [2], 0, 1), ("typst", TYPST, [2, 1], 7, 0), ("jest", JEST, [1], 0, 0),
    ), 2):
        key = _case(root, task + i, BASE + log, BASE + log, (sum(counts), sum(counts)))
        tools[key] = (runner, counts, skip, empty)
    _case(root, task + 5, "", "", (0, 0), "failed")
    _case(root, task + 6, first, second, (n + 1, n + 2), "inconsistent")
    raw = _call(root, "--checks", "--strict", code=0)
    run = json.loads(raw)["runs"][0]
    measured = _records(run, 5, 0, 0)
    checks = run["checks"]
    assert checks["by_runner"]["go_packages"]["empty_packages"] == 2
    assert checks["by_runner"]["typst"]["multiple_sessions"] == 2
    assert checks["pytest_overlap"] == dict(cases=2, with_shared_ids=1, shared=n, distinct=3 * n + 5)
    assert measured[same]["runner"] == "pytest"
    assert measured[same]["overlap"] == dict(shared=n, first_only=1, second_only=2, distinct=n + 3)
    assert all(s["skipped"] == 1 for s in measured[same]["suites"])
    assert measured[split]["overlap"] == dict(shared=0, first_only=n + 1, second_only=n + 1, distinct=2 * (n + 1))
    for key, (runner, counts, skip, empty) in tools.items():
        assert measured[key]["runner"] == runner and measured[key]["overlap"] is None
        for result in measured[key]["suites"]:
            assert result["sessions"] == counts and result["skipped"] == skip and result["empty_packages"] == empty
    assert "checks" not in json.loads(_call(root, code=0))["runs"][0]
    text = _call(root, "--checks", code=0, human=True)
    assert "package results" in text and "pytest" in text
    receipt = root / "coop" / same / "eval.json"
    receipt.write_bytes(receipt.read_bytes() + b" ")
    changed = _cooper_checks.audit(root, run)
    actual = _records(dict(run, checks=changed), 5, 1, 0)
    assert actual[same]["reason"] == "receipt_changed"


def _partial(rng: Random, root: Path, task: int) -> None:
    first, second = rng.sample(("early", "late", "other"), 2)
    log = BASE + _session([first]) + _session([second, "extra"], True)
    other = BASE + _session(["extra", "elsewhere"])
    key = _case(root, task, log, other, (1, 2), "lead")
    page = _call(root, root, "--checks", "--strict", "--changes", "--html", code=1, human=True)
    assert "Test counts differ" in page and "Exit 1" in page and "Saved test counts" in page
    initial = _call(root, "--checks", code=0)
    assert _call(root, "--checks", "--strict", code=1) == initial
    result = _records(json.loads(initial)["runs"][0], 1, 0, 1)[key]
    assert result["runner"] == "pytest"
    assert result["overlap"] == dict(shared=1, first_only=2, second_only=1, distinct=4)
    a, b = result["suites"]
    assert (a["reported"], a["sessions"], a["passed"], a["skipped"]) == (1, [1, 2], 3, 1)
    assert (b["reported"], b["sessions"], b["passed"]) == (2, [2], 2)


def _faults(rng: Random, root: Path, task: int) -> None:
    session = _session(["alpha"])
    clean = BASE + session
    bad = [
        None, "", PRIVATE, session, BASE + clean, clean.replace("c" * 40, "a" * 40),
        clean.replace("collected 1 item", "collected 2 items"), clean.replace("PASSED", "FAILED"),
        clean.replace("1 passed", "5 passed"), clean + session, clean.split(" [100%]")[0],
        BASE + f"{PRIVATE} tool said 1 passed\n", BASE + JEST, BASE + TYPST, BASE + GO,
        clean.replace("test_alpha", "test_\x00alpha"), clean + _session(["beta"], root="/workspace/other"),
        clean.replace("[100%]", "[ 50%]"), clean.replace(ROOT, "/workspace/../repo"),
    ]
    for extra in (JEST, GO, TYPST, "1 failed in 0.03s\n", "ERROR collecting tests/sample.py\n",
                  "  === 1 error in 0.01s ===\n", "Test Suites: 1 failed, 1 total\n", "FAIL\tmodule\n"):
        bad.extend((clean + extra, BASE + extra + session, clean + extra + _session(["next"])))
    for i, sample in enumerate(rng.sample(bad, len(bad))):
        _case(root, task + i, clean, sample, (1, 1))
    extras = [
        (GO, GO.replace("0.003s", "0.003s [no tests to run]")),
        (GO, GO.replace("example.com/unused", "example.com/unit")),
        (JEST, JEST.replace("1 passed, 1 total", "2 passed, 2 total")),
        (JEST, JEST.replace("PASS Web", "FAIL Web")),
        (TYPST, TYPST.replace("0 failed", "1 failed")),
        (TYPST, TYPST.replace(CARGO, "", 1)),
    ]
    for i, (a, b) in enumerate(extras, len(bad)):
        _case(root, task + i, BASE + a, BASE + b, (1, 1))
    count = len(bad) + len(extras)
    raw = _call(root, "--strict", "--checks", code=2)
    _records(json.loads(raw)["runs"][0], count, count, 0)


def run_checks(seed: int, root: Path) -> None:
    rng = Random(seed)
    start = rng.randrange(1, 10_000)
    home = root / f"cooper-checks-{seed}"
    valid, mismatch, bad, empty = (home / folder for folder in ("valid", "mismatch", "bad", "empty"))
    _valid(rng, valid, start)
    _partial(rng, mismatch, start)
    _faults(rng, bad, start)
    _case(empty, start, "", "", (0, 0), "failed")
    _records(json.loads(_call(empty, "--checks", "--strict", code=2))["runs"][0], 0, 0, 0)
    both = json.loads(_call(valid, mismatch / "coop", "--checks", "--changes", "--strict", code=1))
    _records(both["runs"][0], 5, 0, 0)
    _records(both["runs"][1], 1, 0, 1)
    _call(mismatch, bad, "--checks", "--strict", code=2, human=True)
    assert both["comparison"]["pass_to_pass"] == 1
