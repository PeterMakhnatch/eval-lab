from __future__ import annotations

import argparse
import math
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import trace_audit
from .rt_common import canon

MAX_RUNS = 256

def rate_arg(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("must be a number from 0 to 1")
    return value


def bounded_int(low: int, high: int) -> Callable[[str], int]:
    assert 0 <= low <= high

    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}") from exc
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be an integer from {low} to {high}")
        return value

    return parse


def _run_kind(path: Path) -> str | None:
    if not path.is_dir() or path.is_symlink():
        return None
    if (path / "events.jsonl").is_file() or any(path.glob("*.stdout.log")):
        return "native"
    if (path / "result.json").is_file() and (path / "agent" / "trajectory.json").is_file():
        return "harbor"
    return None


def discover_runs(paths: Sequence[Path]) -> tuple[tuple[Path, str], ...]:
    assert 0 < len(paths) <= MAX_RUNS
    found: dict[Path, str] = {}
    for path in paths:
        if not path.exists():
            raise ValueError(f"path does not exist: {path}")
        kind = _run_kind(path)
        if kind is not None:
            found[path.resolve()] = kind
            continue
        if not path.is_dir():
            raise ValueError(f"not a run directory: {path}")
        children = sorted(child for child in path.iterdir() if child.is_dir() and not child.is_symlink())
        for child in children[: MAX_RUNS + 1]:
            child_kind = _run_kind(child)
            if child_kind is not None:
                found[child.resolve()] = child_kind
        if len(found) > MAX_RUNS:
            raise ValueError(f"more than {MAX_RUNS} runs selected")
    if not found:
        raise ValueError("no native runs or Harbor trials found")
    return tuple(sorted(found.items()))


def ratio(numerator: int, denominator: int) -> float:
    assert numerator >= 0 and denominator >= 0
    return round(numerator / denominator, 6) if denominator else 0.0


def capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def log_lines(calls: Sequence[tuple[str, str, bool]]) -> list[str]:
    assert len(calls) <= trace_audit.MAX_STEPS
    lines = []
    for index, (tool, command, failed) in enumerate(calls):
        call_id = f"call-{index}"
        lines.append(canon({"type": "tool_execution_start", "toolCallId": call_id,
                            "toolName": tool, "args": {"command": command}}))
        lines.append(canon({"type": "tool_execution_end", "toolCallId": call_id,
                            "isError": failed, "result": "failed" if failed else "ok"}))
    return lines


def harbor_step(index: int, command: str, ok: bool) -> dict[str, Any]:
    call_id = f"call-{index}"
    return {"step_id": index, "source": "agent", "tool_calls": [
        {"tool_call_id": call_id, "function_name": "bash", "arguments": {"command": command}}],
        "observation": {"results": [{"source_call_id": call_id, "content": f"exit code {0 if ok else 1}"}]}}
