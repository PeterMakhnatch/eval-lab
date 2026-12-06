from __future__ import annotations

import argparse
import json
import math
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import audit, builder
from .rt_common import canon
from .spec import TaskContent

SCHEMA = 1
DEFAULT_MAX_BUILD_MS = 1000.0
DEFAULT_MAX_AUDIT_MS = 500.0
MAX_SUITES = 128


def _timing_budget(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.gate_timing",
        description="Measure suite build and audit gate timings.",
    )
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--max-build-ms", type=_timing_budget, default=DEFAULT_MAX_BUILD_MS)
    parser.add_argument("--max-audit-ms", type=_timing_budget, default=DEFAULT_MAX_AUDIT_MS)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path)
    return parser


def _selected_mode(content: TaskContent, requested: str | None) -> str:
    if requested is None:
        return content.modes[0] if content.modes else "team"
    if requested not in content.modes:
        supported = ", ".join(content.modes) or "none"
        raise ValueError(f"task {content.name} does not support mode {requested}; supported: {supported}")
    return requested


def _select(
    contents: Sequence[TaskContent], task: str | None, mode: str | None
) -> tuple[tuple[TaskContent, str], ...]:
    assert 0 < len(contents) <= MAX_SUITES
    names = [content.name for content in contents]
    assert len(names) == len(set(names)), names
    if task is not None and task not in names:
        raise ValueError(f"unknown task: {task}; expected one of {', '.join(sorted(names))}")
    selected = [content for content in contents if task is None or content.name == task]
    return tuple((content, _selected_mode(content, mode)) for content in selected)


def _measure_suite(
    content: TaskContent,
    mode: str,
    out_root: Path,
    max_build_ms: float,
    max_audit_ms: float,
    clock: Callable[[], float],
) -> dict[str, Any]:
    build_start = clock()
    entry = builder.write_task(
        content,
        mode,
        out_root,
        token_seed=builder.DEFAULT_TOKEN_SEED,
        overwrite=False,
    )
    build_end = clock()
    audit_start = clock()
    audited = audit.audit_content(content)
    audit_end = clock()
    build_ms = (build_end - build_start) * 1000.0
    audit_ms = (audit_end - audit_start) * 1000.0
    assert math.isfinite(build_ms) and build_ms >= 0
    assert math.isfinite(audit_ms) and audit_ms >= 0
    breaches = sorted(
        name
        for name, value, limit in (
            ("build_ms", build_ms, max_build_ms),
            ("audit_ms", audit_ms, max_audit_ms),
        )
        if value > limit
    )
    return {
        "task": content.name,
        "mode": mode,
        "build_ms": build_ms,
        "audit_ms": audit_ms,
        "total_ms": build_ms + audit_ms,
        "hidden_keys": audited["hidden_keys_checked"],
        "findings_count": len(audited["findings"]),
        "file_count": len(entry["files"]),
        "breaches": breaches,
    }


def build_report(
    contents: Sequence[TaskContent],
    out_root: Path,
    max_build_ms: float = DEFAULT_MAX_BUILD_MS,
    max_audit_ms: float = DEFAULT_MAX_AUDIT_MS,
    task: str | None = None,
    mode: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    assert isinstance(out_root, Path)
    assert math.isfinite(max_build_ms) and max_build_ms >= 0
    assert math.isfinite(max_audit_ms) and max_audit_ms >= 0
    selected = _select(contents, task, mode)
    suites = [
        _measure_suite(content, selected_mode, out_root, max_build_ms, max_audit_ms, clock)
        for content, selected_mode in selected
    ]
    suites.sort(key=lambda row: (-row["total_ms"], row["task"], row["mode"]))
    return {
        "schema": SCHEMA,
        "suites": suites,
        "build_ms": math.fsum(row["build_ms"] for row in suites),
        "audit_ms": math.fsum(row["audit_ms"] for row in suites),
        "breach_count": sum(len(row["breaches"]) for row in suites),
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} build_ms={report['build_ms']} "
        f"audit_ms={report['audit_ms']} breach_count={report['breach_count']}"
    ]
    for row in report["suites"]:
        breaches = ",".join(row["breaches"]) or "none"
        lines.append(
            f"task={row['task']} mode={row['mode']} build_ms={row['build_ms']} "
            f"audit_ms={row['audit_ms']} total_ms={row['total_ms']} "
            f"hidden_keys={row['hidden_keys']} findings_count={row['findings_count']} "
            f"file_count={row['file_count']} breaches={breaches}"
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    failed = report["breach_count"] > 0 or any(
        row["findings_count"] > 0 for row in report["suites"]
    )
    return int(args.strict and failed)


def _execute(
    args: argparse.Namespace,
    contents: Sequence[TaskContent],
    out_root: Path,
    clock: Callable[[], float],
) -> int:
    report = build_report(
        contents,
        out_root,
        max_build_ms=args.max_build_ms,
        max_audit_ms=args.max_audit_ms,
        task=args.task,
        mode=args.mode,
        clock=clock,
    )
    return _emit(args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with tempfile.TemporaryDirectory(prefix="repo-suites-gate-timing-") as temporary:
            return _execute(args, builder.all_contents(), Path(temporary), time.monotonic)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _clock(values: Sequence[float]) -> Callable[[], float]:
    ticks = iter(values)
    return lambda: next(ticks)


def _dst_fake_clock(content: TaskContent, root: Path) -> dict[str, Any]:
    values = (10.0, 10.125, 20.0, 20.25)
    first = build_report((content,), root / "first", clock=_clock(values))
    second = build_report((content,), root / "second", clock=_clock(values))
    assert canon(first) == canon(second)
    row = first["suites"][0]
    assert row["build_ms"] == 125.0 and row["audit_ms"] == 250.0
    assert row["total_ms"] == 375.0 and not row["breaches"]
    assert first["build_ms"] == 125.0 and first["audit_ms"] == 250.0
    assert first["breach_count"] == 0
    return first


def _dst_strict(content: TaskContent, root: Path) -> None:
    argv = (
        "--task", content.name,
        "--max-build-ms", "100",
        "--max-audit-ms", "200",
        "--strict", "--json",
    )
    args = build_parser().parse_args(argv)
    values = (10.0, 10.125, 20.0, 20.25)
    code, output, errors = _capture(
        lambda: _execute(args, (content,), root / "strict", _clock(values))
    )
    report = json.loads(output)
    assert code == 1 and errors == ""
    assert report["breach_count"] == 2
    assert report["suites"][0]["breaches"] == ["audit_ms", "build_ms"]
    args.strict = False
    code, _, errors = _capture(
        lambda: _execute(args, (content,), root / "nonstrict", _clock(values))
    )
    assert code == 0 and errors == ""


def _dst_real(content: TaskContent, root: Path) -> None:
    report = build_report((content,), root / "real")
    row = report["suites"][0]
    audited = audit.audit_content(content)
    assert row["task"] == content.name and row["mode"] == content.modes[0]
    assert row["file_count"] > 0
    assert row["hidden_keys"] == audited["hidden_keys_checked"]
    assert row["findings_count"] == len(audited["findings"])
    assert row["total_ms"] == row["build_ms"] + row["audit_ms"]
    assert report["build_ms"] == row["build_ms"]
    assert report["audit_ms"] == row["audit_ms"]


def _dst_main(content: TaskContent, root: Path) -> None:
    for argv in (("--task",), ("--task", "not-a-real-suite"), ("--task", content.name, "--mode", "invalid")):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors
    for option in ("--max-build-ms", "--max-audit-ms"):
        for value in ("-1", "nan", "inf", "-inf"):
            code, output, errors = _capture(lambda option=option, value=value: main((option, value)))
            assert code == 2 and output == "" and "error:" in errors
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--max-build-ms" in output and errors == ""
    selected = ("--task", content.name, "--json")
    code, output, errors = _capture(lambda: main(selected))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    target = root / "nested" / "timing.json"
    code, output, errors = _capture(lambda: main((*selected, "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    assert target.read_text(encoding="utf-8") == canon(json.loads(target.read_text(encoding="utf-8"))) + "\n"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    contents = builder.all_contents()
    content = contents[0]
    _dst_fake_clock(content, root)
    _dst_strict(content, root)
    _dst_real(content, root)
    _dst_main(content, root)
    args = build_parser().parse_args(())
    assert args.task is None and args.mode is None and args.out is None
    assert args.max_build_ms == DEFAULT_MAX_BUILD_MS
    assert args.max_audit_ms == DEFAULT_MAX_AUDIT_MS
    assert not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
