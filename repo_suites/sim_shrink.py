from __future__ import annotations

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon, sha256_text

SCHEMA = 1
MAX_CASE_BYTES = 1 << 20
MAX_FAULTS = 256
MAX_EVALUATIONS = 4096
MAX_OUTPUT_BYTES = 65_536
DEFAULT_MAX_EVALUATIONS = 128
CASE_PLACEHOLDER = "{case}"
Replay = Callable[[dict[str, Any]], bool]


def _bounded_int(raw: str, minimum: int, maximum: int) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if not minimum <= value <= maximum:
        raise argparse.ArgumentTypeError(f"must be between {minimum} and {maximum}")
    return value


def _positive_timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite positive number") from exc
    if not math.isfinite(value) or not 0.001 <= value <= 60.0:
        raise argparse.ArgumentTypeError("must be between 0.001 and 60 seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.sim_shrink",
        description="Minimize a failing DST seed into a one-minimal fault schedule.",
    )
    parser.add_argument("case", type=Path, help="JSON case with an integer seed and a schedule array")
    parser.add_argument("--max-evals", type=lambda raw: _bounded_int(raw, 1, MAX_EVALUATIONS),
                        default=DEFAULT_MAX_EVALUATIONS, help="maximum replay evaluations, including the baseline")
    parser.add_argument("--max-faults", type=lambda raw: _bounded_int(raw, 1, MAX_FAULTS),
                        default=MAX_FAULTS, help="maximum accepted input schedule length")
    parser.add_argument("--timeout", type=_positive_timeout, default=10.0,
                        help="timeout in seconds for each replay")
    parser.add_argument("--failure-exit", type=lambda raw: _bounded_int(raw, 1, 125), default=1,
                        help="replay exit code that reproduces the target failure")
    parser.add_argument("--marker", help="required substring in replay stdout or stderr")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless a complete one-minimal result is found")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    parser.add_argument("--replay", nargs=argparse.REMAINDER, required=True,
                        help="replay argv; {case} is replaced, otherwise the case path is appended")
    return parser


def _validate_case(value: Any, max_faults: int) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("case must be a JSON object")
    if type(value.get("seed")) is not int or value["seed"] < 0:
        raise ValueError("case seed must be a nonnegative integer")
    schedule = value.get("schedule")
    if not isinstance(schedule, list):
        raise ValueError("case schedule must be an array")
    if len(schedule) > max_faults:
        raise ValueError(f"case schedule exceeds the {max_faults}-fault limit")
    if any(not isinstance(fault, dict) or not fault for fault in schedule):
        raise ValueError("every scheduled fault must be a nonempty JSON object")
    try:
        encoded = canon(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("case must contain finite JSON values") from exc
    if len(encoded.encode("utf-8")) > MAX_CASE_BYTES:
        raise ValueError(f"case exceeds {MAX_CASE_BYTES} encoded bytes")
    return {**value, "schedule": list(schedule)}


def _load_case(path: Path, max_faults: int) -> dict[str, Any]:
    if path.stat().st_size > MAX_CASE_BYTES:
        raise ValueError(f"case exceeds {MAX_CASE_BYTES} bytes")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid case JSON: {exc.msg}") from exc
    return _validate_case(value, max_faults)


def _attempt(
    case: dict[str, Any], schedule: list[dict[str, Any]], replay: Replay,
    cache: dict[str, bool], max_evaluations: int,
) -> bool | None:
    key = canon(schedule)
    if key in cache:
        return cache[key]
    if len(cache) >= max_evaluations:
        return None
    candidate = {**case, "schedule": schedule}
    reproduced = replay(candidate)
    if not isinstance(reproduced, bool):
        raise ValueError("replay must return a boolean")
    cache[key] = reproduced
    return reproduced


def _report(
    case: dict[str, Any], schedule: list[dict[str, Any]], status: str, evaluations: int
) -> dict[str, Any]:
    minimized = {**case, "schedule": schedule}
    return {
        "schema": SCHEMA,
        "ok": status == "minimal",
        "status": status,
        "seed": case["seed"],
        "task": case.get("task"),
        "control": case.get("control"),
        "initial_faults": len(case["schedule"]),
        "minimal_faults": len(schedule),
        "evaluations": evaluations,
        "schedule": schedule,
        "case": minimized,
        "input_sha256": sha256_text(canon(case)),
        "case_sha256": sha256_text(canon(minimized)),
    }


def shrink_case(
    case: dict[str, Any], replay: Replay, *, max_evaluations: int = DEFAULT_MAX_EVALUATIONS,
    max_faults: int = MAX_FAULTS,
) -> dict[str, Any]:
    validated = _validate_case(case, max_faults)
    if not 1 <= max_evaluations <= MAX_EVALUATIONS:
        raise ValueError(f"max_evaluations must be between 1 and {MAX_EVALUATIONS}")
    schedule = list(validated["schedule"])
    cache: dict[str, bool] = {}
    baseline = _attempt(validated, schedule, replay, cache, max_evaluations)
    assert baseline is not None
    if not baseline:
        return _report(validated, schedule, "not_reproduced", len(cache))
    granularity = 2
    for _ in range(2 * MAX_FAULTS + 2):
        if not schedule:
            return _report(validated, schedule, "minimal", len(cache))
        width = (len(schedule) + granularity - 1) // granularity
        reduced = False
        for start in range(0, len(schedule), width):
            candidate = schedule[:start] + schedule[start + width:]
            reproduced = _attempt(validated, candidate, replay, cache, max_evaluations)
            if reproduced is None:
                return _report(validated, schedule, "evaluation_limit", len(cache))
            if reproduced:
                schedule = candidate
                granularity = 2
                reduced = True
                break
        if reduced:
            continue
        if granularity >= len(schedule):
            return _report(validated, schedule, "minimal", len(cache))
        granularity = min(len(schedule), granularity * 2)
    raise AssertionError("bounded shrink loop did not terminate")


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"seed={report['seed']} status={report['status']} "
        f"initial_faults={report['initial_faults']} minimal_faults={report['minimal_faults']} "
        f"evaluations={report['evaluations']}"
    ]
    if report.get("task") is not None:
        lines.append(f"task={report['task']} control={report.get('control')}")
    for index, fault in enumerate(report["schedule"]):
        lines.append(f"fault[{index}]={canon(fault)}")
    lines.append(f"case_sha256={report['case_sha256']}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: dict[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    text = rendered + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _tail(path: Path) -> str:
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - MAX_OUTPUT_BYTES))
        return handle.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")


def _wait(process: subprocess.Popen[bytes], timeout: float) -> int:
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise ValueError(f"replay timed out after {timeout} seconds") from exc


def _command_replay(
    command: Sequence[str], workspace: Path, timeout: float, failure_exit: int, marker: str | None
) -> Replay:
    if not command:
        raise ValueError("--replay requires a command")
    candidate_path = workspace.resolve() / "candidate.json"
    stdout_path = workspace / "replay.stdout"
    stderr_path = workspace / "replay.stderr"

    def replay(case: dict[str, Any]) -> bool:
        candidate_path.write_text(canon(case) + "\n", encoding="utf-8")
        replaced = any(CASE_PLACEHOLDER in part for part in command)
        argv = [part.replace(CASE_PLACEHOLDER, str(candidate_path)) for part in command]
        if not replaced:
            argv.append(str(candidate_path))
        env = dict(os.environ)
        env["SIM_SHRINK_CASE"] = str(candidate_path)
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            process = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                env=env, start_new_session=True,
            )
            code = _wait(process, timeout)
        if code == 0:
            return False
        if code != failure_exit:
            raise ValueError(f"replay exited with unexpected status {code}; expected 0 or {failure_exit}")
        return marker is None or marker in _tail(stdout_path) or marker in _tail(stderr_path)

    return replay


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        case = _load_case(args.case, args.max_faults)
        with tempfile.TemporaryDirectory(prefix="repo-suites-sim-shrink-") as raw:
            replay = _command_replay(args.replay, Path(raw), args.timeout, args.failure_exit, args.marker)
            report = shrink_case(case, replay, max_evaluations=args.max_evals)
        return _emit(args, report)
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


def _dst_algorithm() -> None:
    case = {"seed": 17, "task": "queue", "control": "literal_policy",
            "schedule": [{"id": f"fault-{index}"} for index in range(6)]}

    def replay(candidate: dict[str, Any]) -> bool:
        identities = {fault["id"] for fault in candidate["schedule"]}
        return {"fault-1", "fault-4"} <= identities

    first = shrink_case(case, replay)
    second = shrink_case(case, replay)
    assert first == second and first["ok"] and first["status"] == "minimal"
    assert [fault["id"] for fault in first["schedule"]] == ["fault-1", "fault-4"]
    assert first["evaluations"] <= DEFAULT_MAX_EVALUATIONS
    limited = shrink_case(case, replay, max_evaluations=1)
    assert limited["status"] == "evaluation_limit" and not limited["ok"]
    missing = shrink_case(case, lambda _: False)
    assert missing["status"] == "not_reproduced" and missing["evaluations"] == 1
    independent = shrink_case(case, lambda _: True)
    assert independent["schedule"] == [] and independent["ok"]
    try:
        shrink_case(case, lambda _: (_ for _ in ()).throw(ValueError("injected replay fault")))
    except ValueError as exc:
        assert str(exc) == "injected replay fault"
    else:
        raise AssertionError("replay fault was not propagated")


def _dst_help() -> None:
    def parse_help() -> int:
        build_parser().parse_args(["--help"])
        return 0

    code, output, errors = _capture(parse_help)
    assert code == 0 and errors == "" and "--max-evals" in output
    assert "--strict" in output and "--json" in output and "--out" in output


def _dst_cli(root: Path) -> None:
    case_path = root / "case.json"
    case_path.write_text(canon({"seed": 3, "task": "api", "schedule": [{"id": "keep"}, {"id": "drop"}]}),
                         encoding="utf-8")
    script = root / "replay.py"
    script.write_text(
        "import json, sys\n"
        "with open(sys.argv[1], encoding='utf-8') as handle:\n"
        "    case = json.load(handle)\n"
        "ids = {fault['id'] for fault in case['schedule']}\n"
        "if 'keep' in ids:\n"
        "    print('REPRODUCED')\n"
        "    raise SystemExit(1)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    output_path = root / "nested" / "report.json"
    argv = [str(case_path), "--json", "--strict", "--out", str(output_path),
            "--marker", "REPRODUCED", "--max-evals", "8", "--replay",
            sys.executable, str(script), CASE_PLACEHOLDER]
    code, output, errors = _capture(lambda: main(argv))
    assert code == 0 and errors == "" and output_path.read_text(encoding="utf-8") == output
    report = json.loads(output)
    assert report["ok"] and report["schedule"] == [{"id": "keep"}]
    assert report["evaluations"] == 4
    code, text, errors = _capture(lambda: _emit(
        argparse.Namespace(json=False, strict=True, out=None),
        {"seed": 3, "status": "not_reproduced", "initial_faults": 2, "minimal_faults": 2,
         "evaluations": 1, "schedule": [], "case_sha256": "0" * 64, "ok": False},
    ))
    assert code == 1 and errors == "" and "status=not_reproduced" in text


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_algorithm()
    _dst_help()
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
