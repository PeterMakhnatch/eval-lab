from __future__ import annotations

import argparse
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TypedDict

from .make_recipe_elision import ProbeFault, Runner, make_runner
from .rt_common import canon

_RULES = {"plain": "", "delete-on-error": ".DELETE_ON_ERROR:\n", "phony": ".PHONY: artifact\n"}
_RECIPE = (
    "artifact:\n"
    "\t@printf 'header\\n' > $@\n"
    "\t@printf '%s' '$(ATTEMPT)' > writer && if test '$(ATTEMPT)' = interrupt; then exit 23; fi\n"
    "\t@printf 'payload\\n' >> $@\n"
)
_TARGETS = {b"header\n": "partial", b"header\npayload\n": "complete"}
_WRITERS = {b"interrupt": "interrupt", b"retry": "retry"}
_READ_LIMIT = 32
_REUSED = "reused_partial_target"


class Attempt(TypedDict):
    exit_code: int
    target: str
    last_writer: str


class Case(TypedDict):
    case: str
    interrupt: Attempt
    retry: Attempt
    verdict: str


class Report(TypedDict):
    schema: int
    ok: bool
    findings: int
    cases: list[Case]


def _state(path: Path, states: Mapping[bytes, str]) -> str:
    assert 0 < len(states) <= 2 and all(len(key) < _READ_LIMIT for key in states)
    try:
        with path.open("rb") as stream:
            data = stream.read(_READ_LIMIT)
    except FileNotFoundError:
        return "missing"
    return states.get(data, "unexpected")


def _attempt(directory: Path, runner: Runner, phase: str) -> Attempt:
    assert phase in ("interrupt", "retry")
    code, _ = runner((f"ATTEMPT={phase}", "artifact"), directory, {"MAKEFLAGS": "", "GNUMAKEFLAGS": ""})
    return {
        "exit_code": code,
        "target": _state(directory / "artifact", _TARGETS),
        "last_writer": _state(directory / "writer", _WRITERS),
    }


def _verdict(first: Attempt, retry: Attempt) -> str:
    if first["exit_code"] <= 0 or first["last_writer"] != "interrupt" or first["target"] not in ("partial", "missing"):
        return "fault_not_observed"
    if retry["exit_code"] != 0:
        return "retry_failed"
    if retry["target"] == "complete" and retry["last_writer"] == "retry":
        return "rebuilt"
    if first["target"] == retry["target"] == "partial" and retry["last_writer"] == "interrupt":
        return _REUSED
    return "unexpected_retry_output"


def build_report(case: str, runner: Runner, *, scratch: Path | None = None) -> Report:
    if case != "all" and case not in _RULES:
        raise ValueError(f"unknown case: {case!r}")
    cases: list[Case] = []
    with tempfile.TemporaryDirectory(prefix="rs-make-retry-", dir=scratch) as raw:
        for name, directive in _RULES.items():
            if case not in ("all", name):
                continue
            directory = Path(raw) / name
            directory.mkdir()
            (directory / "Makefile").write_text(directive + _RECIPE, encoding="ascii")
            first = _attempt(directory, runner, "interrupt")
            retry = _attempt(directory, runner, "retry")
            cases.append({"case": name, "interrupt": first, "retry": retry, "verdict": _verdict(first, retry)})
    assert 0 < len(cases) <= len(_RULES)
    return {
        "schema": 1,
        "ok": all(row["verdict"] == "rebuilt" for row in cases),
        "findings": sum(row["verdict"] == _REUSED for row in cases),
        "cases": cases,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.make_failed_target_reuse",
        description="Fail a disposable Make recipe after its first write, then retry the same target without cleaning.",
        allow_abbrev=False,
    )
    parser.add_argument("--case", choices=("all", *_RULES), default="all", help="select a Makefile fixture")
    parser.add_argument("--make", default="make", help="GNU Make executable")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    parser.add_argument("--strict", action="store_true", help="exit 1 for reused bytes or an inconclusive probe")
    return parser


def format_text(report: Report) -> str:
    assert 0 < len(report["cases"]) <= len(_RULES)
    lines = []
    for row in report["cases"]:
        first, retry = row["interrupt"], row["retry"]
        lines.append(
            f"{row['case']}: interrupt={first['exit_code']} ({first['target']}), "
            f"retry={retry['exit_code']} ({retry['target']}); {row['verdict']}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.make:
        parser.error("--make must name an executable")
    try:
        report = build_report(args.case, make_runner(args.make))
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    except (OSError, ProbeFault) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return int(args.strict and not report["ok"])


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    report = build_report("all", make_runner(), scratch=root)
    assert not report["ok"] and report["findings"] == 1
    expected = {
        "plain": ("partial", "partial", "interrupt", _REUSED),
        "delete-on-error": ("missing", "complete", "retry", "rebuilt"),
        "phony": ("partial", "complete", "retry", "rebuilt"),
    }
    for row in report["cases"]:
        first, retry = row["interrupt"], row["retry"]
        assert first["exit_code"] > 0 and first["last_writer"] == "interrupt"
        assert retry["exit_code"] == 0
        assert (first["target"], retry["target"], retry["last_writer"], row["verdict"]) == expected[row["case"]]
    plain = report["cases"][0]
    first, retry = plain["interrupt"], plain["retry"]
    assert _verdict({**first, "exit_code": 0}, retry) == "fault_not_observed"
    assert _verdict({**first, "last_writer": "missing"}, retry) == "fault_not_observed"
    assert _verdict(first, {**retry, "exit_code": 2}) == "retry_failed"
    for state in ("missing", "unexpected", "complete"):
        assert _verdict(first, {**retry, "target": state}) == "unexpected_retry_output"
    assert _verdict(first, {**retry, "last_writer": "retry"}) == "unexpected_retry_output"


if __name__ == "__main__":
    raise SystemExit(main())
