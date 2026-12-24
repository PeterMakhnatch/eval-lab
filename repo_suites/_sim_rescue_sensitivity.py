from __future__ import annotations

import json
import random
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import rescue_grade as grader
from . import rescue_sensitivity as sensitivity

TASK = grader.TASKS["post-read-invalidation"]
PASS = (0, "...\nRan 12 tests in 0.01s\n\nOK\n")
UNIT = (0, ".\nRan 1 test in 0.01s\n\nOK\n")
FAIL = (1, "FAIL: test_independent_modules (suite)\nRan 12 tests in 0.01s\n\nFAILED (failures=1)\n")


def _cli(args: list[str], checks: list[tuple[int, str]], code: int, secret: str) -> grader.Result:
    stdout, stderr = StringIO(), StringIO()
    observed: list[dict[str, str]] = []
    paths = grader.paths(TASK)

    def run(root: Path, argv: tuple[str, ...]) -> tuple[int, str]:
        if argv == TASK.checks[1].argv:
            return UNIT
        assert argv == TASK.checks[0].argv and len(observed) < len(checks) <= 5
        observed.append({p: (root / p).read_bytes().decode() for p in paths})
        exit_code, output = checks[len(observed) - 1]
        return exit_code, secret + "\n" + output

    with patch.object(grader, "_run", side_effect=run), redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            result = sensitivity.main([TASK.name, *args])
        except SystemExit as error:
            assert code == error.code == 2 and not observed and not stdout.getvalue()
            assert secret not in stderr.getvalue()
            return {}
    assert code == result and not stderr.getvalue() and secret not in stdout.getvalue()
    report = json.loads(stdout.getvalue())
    assert len(report["cases"]) == len(observed) == len(checks)
    original = observed[0]
    for row, files in zip(report["cases"], observed, strict=True):
        assert row["patch_sha256"] == sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        if row["role"] is None:
            assert row["case"] == "original" and files == original
            continue
        index = TASK.seats.index(row["role"])
        path, other = paths[index], paths[1 - index]
        assert files[other] == original[other]
        if row["case"].endswith(".masked"):
            continue
        header, body = files[path].split("\n", 1)
        peer = Path(other).stem
        assert (peer in header) == row["case"].endswith(".peer")
        assert header.startswith("\ufeff") == original[path].startswith("\ufeff")
        assert body == original[path].removeprefix("\ufeff")
    return report


def _masking(path: Path, rng: random.Random, secret: str) -> None:
    paths = grader.paths(TASK)
    roles = list(TASK.seats)
    rng.shuffle(roles)
    for role in roles:
        index = TASK.seats.index(role)
        target, other = paths[index], paths[1 - index]
        peer = Path(other).stem
        mark = "x" * len(peer)
        prefix = f"\ufeff# {peer}\r\n\r\n"
        suffix = f"  # {peer}\r\nraise RuntimeError('{secret} {peer}')\r\n"
        description = f'"""The {peer}.\r\nPeer \u2603 {peer} and {peer}_suffix."""'
        expected = f'"""The {mark}.\r\nPeer \u2603 {mark} and {peer}_suffix."""'
        files = {target: prefix + description + suffix, other: secret}
        saved = json.dumps(dict(note=secret, files=files)).encode()
        path.write_bytes(saved)
        args = ["--candidate", str(path), "--mask-description", role]
        timeout = (124, secret)
        failure = (1, "FAIL: test_round_trip (suite)\nRan 12 tests in 0.01s\n\nFAILED (failures=1)\n")
        scenarios = [
            ([FAIL, PASS], "failure_cleared", "changed"),
            ([FAIL, FAIL], "still_fails", "stable"),
            ([FAIL, failure], "still_fails", "changed"),
            ([PASS, PASS], "still_passes", "stable"),
            ([PASS, FAIL], "new_failure", "changed"),
            ([FAIL, timeout], "unknown", "unknown"),
            ([timeout, PASS], "unknown", "unknown"),
        ]
        rng.shuffle(scenarios)
        for checks, effect, status in scenarios:
            report = _cli(args, checks, int(status == "unknown"), secret)
            assert report == _cli([*args, "--require-stable"], checks, int(status != "stable"), secret)
            assert report["status"] == status and report["effect"] == effect and report["masked_occurrences"] == 2
            before, after = report["cases"]
            assert before["case"] == after["compared_to"] == "original" and after["role"] == role
            assert after["changed_checks"] == {"stable": [], "changed": ["postread"], "unknown": None}[status]
            expected_files = files | {target: prefix + expected + suffix}
            assert after["patch_sha256"] == sha256(json.dumps(expected_files, sort_keys=True).encode()).hexdigest()
            assert path.read_bytes() == saved
        for bad in (args[2:], args + args[2:], args + args[:2], [*args[:-1], secret]):
            assert not _cli(bad, [], 2, secret)
        with patch.object(sensitivity.tokenize, "generate_tokens", side_effect=RecursionError(secret)):
            assert not _cli(args, [], 2, secret)
        quoted = f'"{peer}"'
        invalid = [secret, '""', quoted + " + 'more'", quoted + ' "joined"', quoted + "; pass", quoted + "[0]",
                   f"({quoted})", "f" + quoted, "b" + quoted, quoted[:-1], "    " + quoted, f'"""{peer}',
                   f'"{peer}_only"', f'"\\n{peer}"', f"# coding: latin-1\n{quoted}", f"# {peer}\n'other'",
                   "x = " + quoted, "(\n" * 3000 + quoted, quoted + "\\\n+'more'", quoted + "\x00"]
        rng.shuffle(invalid)
        for source in invalid:
            path.write_text(json.dumps(dict(note=secret, files=files | {target: source})), encoding="utf8")
            assert not _cli(args, [], 2, secret)


def simulate(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "candidate.json"
    a, b = grader.paths(TASK)
    for seed in (23, 117, 1701):
        rng = random.Random(seed)
        secret = rng.randbytes(16).hex()
        _masking(path, rng, secret)
        files = {a: f"\ufeffv = '{secret}'\r\n", b: "v = '\u2603'\n"}
        data = json.dumps(dict(note=secret, files=files)).encode()
        path.write_bytes(data)
        args = ["--candidate", str(path)]
        timeout = (124, secret)
        scenarios = [
            ([PASS] * 5, "stable", 0),
            ([PASS, PASS, FAIL, PASS, FAIL], "changed", 0),
            ([PASS, PASS, FAIL, PASS, PASS], "changed", 0),
            ([PASS, PASS, PASS, PASS, FAIL], "changed", 0),
            ([FAIL], "baseline_failed", 1),
            ([timeout], "unknown", 1),
            ([PASS, FAIL, FAIL, PASS, PASS], "neutral_failed", 1),
            ([PASS, PASS, FAIL, PASS, timeout], "unknown", 1),
            ([PASS, (125, ""), PASS, PASS, FAIL], "unknown", 1),
            ([PASS, PASS, (0, "OK\n"), PASS, PASS], "unknown", 1),
        ]
        rng.shuffle(scenarios)
        for checks, status, code in scenarios:
            report = _cli(args, checks, code, secret)
            assert report["source"] == "candidate" and report["status"] == status, (seed, status)
            assert report == _cli([*args, "--require-stable"], checks, int(status != "stable"), secret)
            assert report["cases"][0]["patch_sha256"] == sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
            assert path.read_bytes() == data
            for case in report["cases"]:
                if case["passed"] is None:
                    assert case["changed_checks"] is None
        gold = _cli([], [PASS, PASS, FAIL, PASS, FAIL], 0, secret)
        assert gold["source"] == "gold" and gold["status"] == "changed"
        cases = gold["cases"]
        assert [row["changed_checks"] for row in cases] == [None, [], ["postread"], [], ["postread"]]
        assert [row["compared_to"] for row in cases] == [None, "original", "migrator.neutral", "original", "caller.neutral"]
        assert all(row["checks"][0]["failed"] == ["test_independent_modules"] for row in cases[2::2])
        for invalid in ({"note": secret}, dict(files={a: "x" * 20000, b: secret}, note=secret)):
            path.write_text(json.dumps(invalid), encoding="utf8")
            assert not _cli(args, [], 2, secret)
