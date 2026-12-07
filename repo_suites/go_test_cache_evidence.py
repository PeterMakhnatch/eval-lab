from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO, TextIO

from .rt_common import canon

MAX_INPUT_BYTES = 64 << 20
MAX_LINE_BYTES = 2 << 20
MAX_EVENTS = 200_000
MAX_PACKAGES = 1_024
MAX_NAME_CHARS = 4_096
MAX_ACTION_CHARS = 64
MAX_OUTPUT_LINE_CHARS = 1 << 20

_OK_SUMMARY = re.compile(
    r"ok(?:  )?\t([^\t\r\n]+)\t\(cached\)"
    r"(?:\tcoverage: [^\r\n]+)?"
    r"(?: \[no (?:tests to run|fuzz tests to fuzz)\])?(?:\r?\n)?"
)
_TERMINAL_ACTIONS = frozenset(("pass", "fail", "skip"))


@dataclass(slots=True)
class _PackageState:
    complete: bool = False
    cached_summary: bool = False
    fragment: StringIO | None = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.go_test_cache_evidence",
        description=(
            "Reduce go test -json events to packages with proven cached results "
            "and packages whose terminal result is missing."
        ),
        epilog=(
            "A cache hit needs a package-level ok summary with (cached) in its timing "
            "field immediately before a package pass. Go build events are excluded."
        ),
    )
    parser.add_argument(
        "path",
        nargs="?",
        type=Path,
        default=Path("-"),
        help="go test -json JSONL file, or - for standard input (default)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 if cached packages or incomplete packages are found",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="write the report to this file instead of standard output; create parent directories",
    )
    return parser


def _json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _validate_name(event: dict[str, Any], key: str, location: str) -> None:
    value = event.get(key)
    if not isinstance(value, str) or len(value) > MAX_NAME_CHARS:
        raise ValueError(f"{location}: invalid {key}")
    if not value and key == "Test":
        return
    if not value or not value.isprintable():
        raise ValueError(f"{location}: invalid {key}")


def _parse_event(raw: bytes, location: str) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{location}: input is not UTF-8") from exc
    try:
        event = json.loads(text, parse_constant=_json_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{location}: malformed JSON: {exc}") from exc
    if not isinstance(event, dict):
        raise ValueError(f"{location}: expected a JSON object")
    action = event.get("Action")
    if not isinstance(action, str) or not action or len(action) > MAX_ACTION_CHARS:
        raise ValueError(f"{location}: invalid Action")
    _validate_name(event, "ImportPath" if action.startswith("build-") else "Package", location)
    if "Test" in event:
        _validate_name(event, "Test", location)
    if action in ("output", "build-output") and not isinstance(event.get("Output"), str):
        raise ValueError(f"{location}: output event requires an Output string")
    return event


def _cached_summary(line: str, package: str) -> bool:
    match = _OK_SUMMARY.fullmatch(line)
    return match is not None and match[1] == package


def _package_output(state: _PackageState, output: str, package: str, location: str) -> None:
    state.cached_summary = False
    if state.fragment is not None or not output.endswith("\n"):
        if state.fragment is None:
            state.fragment = StringIO()
        if state.fragment.tell() + len(output) > MAX_OUTPUT_LINE_CHARS:
            raise ValueError(f"{location}: package output exceeds {MAX_OUTPUT_LINE_CHARS} characters")
        state.fragment.write(output)
        if not output.endswith("\n"):
            return
        output = state.fragment.getvalue()
        state.fragment = None
    state.cached_summary = _cached_summary(output, package)


def _apply_event(
    states: dict[str, _PackageState],
    cached: set[str],
    event: dict[str, Any],
    location: str,
) -> None:
    action = event["Action"]
    if action.startswith("build-"):
        return
    package = event["Package"]
    state = states.get(package)
    if state is None:
        if len(states) >= MAX_PACKAGES:
            raise ValueError(f"{location}: input exceeds {MAX_PACKAGES} packages")
        state = _PackageState()
        states[package] = state
    scoped = bool(event.get("Test"))
    state.complete = not scoped and action in _TERMINAL_ACTIONS
    if not scoped and action == "output":
        _package_output(state, event["Output"], package, location)
        return
    if not scoped and action == "pass" and (
        state.cached_summary
        or (state.fragment is not None and _cached_summary(state.fragment.getvalue(), package))
    ):
        cached.add(package)
    state.cached_summary = False
    state.fragment = None


def _read_report(stream: BinaryIO | TextIO, label: str) -> dict[str, list[str]]:
    states: dict[str, _PackageState] = {}
    cached: set[str] = set()
    size = 0
    for number in range(1, MAX_EVENTS + 2):
        raw = stream.readline(MAX_LINE_BYTES + 1)
        if not raw:
            break
        location = f"{label}:{number}"
        if number > MAX_EVENTS:
            raise ValueError(f"{location}: input exceeds {MAX_EVENTS} events")
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        size += len(raw)
        if len(raw) > MAX_LINE_BYTES or size > MAX_INPUT_BYTES:
            raise ValueError(f"{location}: input exceeds line or stream size limit")
        _apply_event(states, cached, _parse_event(raw, location), location)
    if size == 0:
        raise ValueError(f"{label}: input is empty")
    return {
        "cached_packages": sorted(cached),
        "incomplete_packages": sorted(package for package, state in states.items() if not state.complete),
    }


def _load_report(path: Path) -> dict[str, list[str]]:
    if path == Path("-"):
        return _read_report(getattr(sys.stdin, "buffer", sys.stdin), "<stdin>")
    with path.open("rb") as stream:
        return _read_report(stream, str(path))


def _format_text(report: dict[str, list[str]]) -> str:
    lines = ["cached_packages:"]
    lines.extend(f"  {package}" for package in report["cached_packages"])
    lines.append("incomplete_packages:")
    lines.extend(f"  {package}" for package in report["incomplete_packages"])
    return "\n".join(lines)


def _check_destination(path: Path, out: Path | None) -> None:
    if out is None or path == Path("-"):
        return
    if out.exists() and path.samefile(out):
        raise ValueError("--out must not overwrite the input event stream")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        _check_destination(args.path, args.out)
        report = _load_report(args.path)
        rendered = (canon(report) if args.json else _format_text(report)) + "\n"
        if args.out is None:
            sys.stdout.write(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and bool(report["cached_packages"] or report["incomplete_packages"]))


def _dst_call(argv: tuple[str, ...], stdin: str = "") -> tuple[int, str, str]:
    from unittest.mock import patch

    output, errors = StringIO(), StringIO()
    with patch.object(sys, "stdin", StringIO(stdin)), redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cases() -> dict[str, list[dict[str, Any]]]:
    def run(package: str, *outputs: str, end: str = "pass", test: str = "") -> list[dict[str, Any]]:
        assert 1 <= len(outputs) <= 3
        events: list[dict[str, Any]] = [{"Action": "start", "Package": package}]
        for output in outputs:
            event = {"Action": "output", "Package": package, "Output": output}
            if test:
                event["Test"] = test
            events.append(event)
        if end:
            events.append({"Action": end, "Package": package, "Elapsed": 0.0})
        return events

    coverage = "ok  \tex/split\t(cached)\tcoverage: 92.3% of statements in " + "ex/abc," * 150 + "ex/z\n"
    assert 1024 < len(coverage) < 2048
    return {
        "cached": run("ex/hit", "ok  \tex/hit\t(cached)\n"),
        "split": run("ex/split", coverage[:1024], coverage[1024:]),
        "notests": run("ex/empty", "ok  \tex/empty\t(cached) [no tests to run]\n"),
        "fresh": run("ex/fresh", "ok  \tex/fresh\t0.001s\n"),
        "test-log": run("ex/log", "ok  \tex/log\t(cached)\n", test="TestCache"),
        "test-pass": [
            *run("ex/test-pass", "ok  \tex/test-pass\t(cached)\n", end=""),
            {"Action": "pass", "Package": "ex/test-pass", "Test": "TestCache"},
            {"Action": "pass", "Package": "ex/test-pass"},
        ],
        "fail": run("ex/fail", "ok  \tex/fail\t(cached)\n", end="fail"),
        "skip": run("ex/skip", "ok  \tex/skip\t(cached)\n", end="skip"),
        "other": run("ex/other", "ok  \tex/hit\t(cached)\n"),
        "displaced": run("ex/p", "ok  \tex/p\t(cached)\n", "ok  \tex/p\t0.001s\n"),
        "restart": [
            *run("ex/r", "ok  \tex/r\t(cached)\n", end=""),
            {"Action": "start", "Package": "ex/r"}, {"Action": "pass", "Package": "ex/r"},
        ],
        "timing": run("ex/t", "ok  \tex/t\t0.04s (cached)\n"),
        "multiline": run("ex/m", "diagnostic:\nok  \tex/m\t(cached)\n"),
        "truncated": run("ex/cut", "ok  \tex/cut\t(cached)\n", end=""),
        "build": [
            {"Action": "build-output", "ImportPath": "ex/build", "Output": "ok  \tex/build\t(cached)\n"},
            {"Action": "build-fail", "ImportPath": "ex/build"},
        ],
    }


def _dst_stream(seed: int, groups: Sequence[list[dict[str, Any]]]) -> str:
    order = [index for index, events in enumerate(groups) for _ in events]
    assert 0 < len(order) <= 64
    Random(seed).shuffle(order)
    streams = [iter(events) for events in groups]
    return "".join(canon(next(streams[index])) + "\n" for index in order)


def _dst_files(root: Path, stream: str, expected: str) -> None:
    source = root / "events.jsonl"
    source.write_text(stream, encoding="utf-8")
    destination = root / "reports" / "cache.json"
    code, output, errors = _dst_call((str(source), "--strict", "--json", "--out", str(destination)))
    assert (code, output, errors) == (1, "", "")
    assert destination.read_text(encoding="utf-8") == expected
    code, output, errors = _dst_call((str(source),))
    assert code == 0 and not errors and "ex/hit" in output and "ex/cut" in output
    code, output, errors = _dst_call((str(source), "--out", str(source)))
    assert code == 2 and not output and "overwrite" in errors
    assert source.read_text(encoding="utf-8") == stream
    code, output, errors = _dst_call((str(root / "missing.jsonl"),))
    assert code == 2 and not output and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    cases = _dst_cases()
    expected = canon({
        "cached_packages": ["ex/empty", "ex/hit", "ex/split"],
        "incomplete_packages": ["ex/cut"],
    }) + "\n"
    for seed in (7, 29, 31):
        stream = _dst_stream(seed, tuple(cases.values()))
        assert _dst_call(("--json", "-"), stream) == (0, expected, "")
        lines = stream.splitlines(keepends=True)
        fault = Random(seed).randrange(len(lines))
        lines[fault] = lines[fault][: len(lines[fault]) // 2] + "\n"
        code, output, errors = _dst_call(("--json",), "".join(lines))
        assert code == 2 and not output and f"<stdin>:{fault + 1}:" in errors
    for case, status in (("cached", 1), ("fresh", 0), ("truncated", 1), ("test-log", 0)):
        code, _, errors = _dst_call(("--strict",), _dst_stream(0, [cases[case]]))
        assert code == status and not errors
    for invalid in ("", "[]\n", '{"Action":"pass"}\n'):
        code, output, errors = _dst_call(("--json",), invalid)
        assert code == 2 and not output and "error:" in errors
    code, output, errors = _dst_call(("--help",))
    assert code == 0 and "--strict" in output and not errors
    with TemporaryDirectory(dir=root) as temporary:
        _dst_files(Path(temporary), _dst_stream(7, tuple(cases.values())), expected)


if __name__ == "__main__":
    raise SystemExit(main())
