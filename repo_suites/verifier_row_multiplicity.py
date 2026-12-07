from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
from pathlib import Path
from typing import TypedDict

from .rt_common import canon

type Rows = tuple[tuple[str], ...]
A = ("A",)
B = ("B",)
EXPECTED = (A, A, B)
CASES = (("reordered", (B, A, A), True), ("wrong_multiplicity", (A, B, B), False))
MAX_REPLY_BYTES = 64


class Case(TypedDict):
    name: str
    actual_rows: Rows
    expected_accept: bool
    accepted: bool


class Report(TypedDict):
    schema: int
    verifier: str
    expected_rows: Rows
    cases: list[Case]
    ok: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_row_multiplicity",
        description="Check that a verifier ignores row order but preserves duplicate counts.",
        epilog='A verifier reads one JSON object with "expected" and "actual" arrays of '
        'one-column rows from stdin. It must exit 0 and print true or false (at most 64 bytes).',
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for an incorrect verdict")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    parser.add_argument("--timeout", type=int, default=5, metavar="SECONDS",
                        help="time limit per verifier call, from 1 to 60 seconds (default: 5)")
    parser.add_argument("--verifier", nargs=argparse.REMAINDER, metavar="ARG",
                        help="trusted command and arguments; put last (default: built-in multiset verifier)")
    return parser


def _reference(expected: Rows, actual: Rows) -> bool:
    return Counter(actual) == Counter(expected)


def _external(command: Sequence[str], timeout: int, expected: Rows, actual: Rows) -> bool:
    request = canon({"expected": expected, "actual": actual}) + "\n"
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(command, input=request.encode("utf-8"), stdout=output,
                                stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        if result.returncode != 0:
            raise ValueError(f"verifier exited {result.returncode} without a valid verdict")
        output.seek(0)
        reply = output.read(MAX_REPLY_BYTES + 1)
    verdict = reply.strip(b" \t\r\n")
    if len(reply) > MAX_REPLY_BYTES or verdict not in (b"true", b"false"):
        raise ValueError("expected a JSON boolean from the verifier")
    return verdict == b"true"


def build_report(verify: Callable[[Rows, Rows], bool], verifier: str) -> Report:
    cases: list[Case] = []
    for name, actual, expected_accept in CASES:
        try:
            accepted = verify(EXPECTED, actual)
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"{name}: verifier timed out after {exc.timeout} seconds") from exc
        except (OSError, ValueError) as exc:
            raise ValueError(f"{name}: {exc}") from exc
        cases.append(Case(name=name, actual_rows=actual, expected_accept=expected_accept, accepted=accepted))
    return Report(schema=1, verifier=verifier, expected_rows=EXPECTED, cases=cases,
                  ok=all(case["accepted"] == case["expected_accept"] for case in cases))


def _text(report: Report) -> str:
    lines = [f"verifier={report['verifier']} expected_rows={canon(report['expected_rows'])}"]
    for case in report["cases"]:
        expected = "accept" if case["expected_accept"] else "reject"
        observed = "accept" if case["accepted"] else "reject"
        lines.append(f"{case['name']}: {canon(case['actual_rows'])} expected={expected} observed={observed}")
    lines.append("PASS" if report["ok"] else "FAIL")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 60:
        parser.error("--timeout must be between 1 and 60 seconds")
    if args.verifier is not None and not 1 <= len(args.verifier) <= 256:
        parser.error("--verifier takes a command with 1 to 256 arguments")
    try:
        if args.verifier is None:
            report = build_report(_reference, "built-in multiset")
        else:
            report = build_report(partial(_external, args.verifier, args.timeout), args.verifier[0])
        text = canon(report) if args.json else _text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(text)
    return int(args.strict and not report["ok"])


def _capture(*argv: str) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


_DST_CHECKER = """import json, sys
request = json.load(sys.stdin)
e, a = request['expected'], request['actual']
assert e == [['A'], ['A'], ['B']]
assert len(a) == len(e) and set(map(tuple, a)) == set(map(tuple, e))
mode = sys.argv[1]
if mode == 'crash' and a.count(['A']) == 1:
    sys.exit(1)
if mode == 'invalid':
    print('no verdict')
elif mode == 'distinct':
    print(json.dumps(len(e) == len(a) and set(map(tuple, e)) == set(map(tuple, a))))
elif mode == 'ordered':
    print(json.dumps(e == a))
else:
    print(json.dumps(sorted(e) == sorted(a)))
"""


def _dst_external() -> None:
    verifier = ("--verifier", sys.executable, "-I", "-S", "-c", _DST_CHECKER)
    for mode, verdicts in (("multiset", [True, False]), ("distinct", [True, True]),
                           ("ordered", [False, False])):
        code, text, err = _capture("--json", "--strict", "--timeout", "2", *verifier, mode)
        assert not err and code == int(mode != "multiset")
        report = json.loads(text)
        assert report["ok"] is (mode == "multiset")
        assert [case["accepted"] for case in report["cases"]] == verdicts
    code, text, err = _capture(*verifier, "distinct")
    assert code == 0 and not err and text.endswith("FAIL\n")
    for mode, diagnostic in (("crash", "wrong_multiplicity: verifier exited 1"),
                             ("invalid", "reordered: expected a JSON boolean")):
        code, text, err = _capture("--strict", *verifier, mode)
        assert code == 2 and not text and diagnostic in err


def _dst_permutations(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(16):
        rows = list(EXPECTED)
        rng.shuffle(rows)
        assert _reference(EXPECTED, tuple(rows))
        rows[rows.index(A)] = B
        rng.shuffle(rows)
        assert len(rows) == len(EXPECTED) and set(rows) == set(EXPECTED)
        assert not _reference(EXPECTED, tuple(rows))


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, text, err = _capture("--help")
    assert code == 0 and not err and "--verifier" in text
    with tempfile.TemporaryDirectory(dir=root) as raw:
        target = Path(raw) / "nested" / "report.json"
        code, text, err = _capture("--strict", "--json", "--out", str(target))
        assert code == 0 and not err and target.read_text(encoding="utf-8") == text
        report = json.loads(text)
        assert text == canon(report) + "\n" and report["ok"]
        assert report["expected_rows"] == [["A"], ["A"], ["B"]]
        reordered, wrong = report["cases"]
        assert reordered["actual_rows"] == [["B"], ["A"], ["A"]]
        assert reordered["expected_accept"] is reordered["accepted"] is True
        assert wrong["actual_rows"] == [["A"], ["B"], ["B"]]
        assert wrong["expected_accept"] is wrong["accepted"] is False
    _dst_permutations(9437)
    _dst_external()
    for flags in (("--verifier",), ("--timeout", "0"), ("--timeout", "61")):
        code, text, err = _capture(*flags)
        assert code == 2 and not text and "error:" in err


if __name__ == "__main__":
    raise SystemExit(main())
