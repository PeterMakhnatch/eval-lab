from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
OOM_EXIT_CODE = 137
MAX_FILE_BYTES = 64 << 10
MAX_COUNTERS = 64
MAX_CGROUP_ID_CHARS = 256
COUNTER_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
CGROUP_LOCAL_OOM_KILL = "cgroup_local_oom_kill"
UNEXPLAINED_EXIT_137 = "unexplained_exit_137"
CGROUP_REPLACED = "cgroup_replaced"
NOT_EXIT_137 = "not_exit_137"
INVALID_SAMPLE = "invalid_sample"


def _cgroup_id(raw: str) -> str:
    if (
        not raw
        or len(raw) > MAX_CGROUP_ID_CHARS
        or any(character.isspace() or ord(character) < 32 for character in raw)
    ):
        raise argparse.ArgumentTypeError("cgroup identity must be nonempty, bounded, and contain no whitespace")
    return raw


def _exit_code(raw: str) -> int:
    try:
        value = int(raw, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("exit code must be an integer between 0 and 255") from exc
    if not 0 <= value <= 255:
        raise argparse.ArgumentTypeError("exit code must be an integer between 0 and 255")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.oom_evidence",
        description="Classify exit 137 with before-and-after memory.events.local counters.",
    )
    parser.add_argument("--before", required=True, type=Path, help="snapshot taken before process exit")
    parser.add_argument("--after", required=True, type=Path, help="snapshot taken after process exit")
    parser.add_argument("--before-cgroup-id", required=True, type=_cgroup_id)
    parser.add_argument("--after-cgroup-id", required=True, type=_cgroup_id)
    parser.add_argument("--exit-code", type=_exit_code, default=OOM_EXIT_CODE)
    parser.add_argument("--strict", action="store_true", help="exit 1 unless a local OOM kill is confirmed")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _read_counters(path: Path) -> dict[str, int]:
    with path.open("rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"{path}: memory.events.local exceeds {MAX_FILE_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: memory.events.local is not UTF-8") from exc
    counters: dict[str, int] = {}
    for line_number, raw in enumerate(text.splitlines(), 1):
        if line_number > MAX_COUNTERS:
            raise ValueError(f"{path}: too many memory.events.local counters")
        if not raw.strip():
            continue
        fields = raw.split()
        if len(fields) != 2:
            raise ValueError(f"{path}:{line_number}: expected a counter name and integer value")
        key, raw_value = fields
        if COUNTER_KEY_RE.fullmatch(key) is None:
            raise ValueError(f"{path}:{line_number}: invalid counter name")
        if key in counters:
            raise ValueError(f"{path}:{line_number}: duplicate counter {key}")
        if not raw_value.isascii() or not raw_value.isdigit():
            raise ValueError(f"{path}:{line_number}: counter {key} must be a nonnegative integer")
        counters[key] = int(raw_value, 10)
    if "oom_kill" not in counters:
        raise ValueError(f"{path}: missing oom_kill counter")
    assert 1 <= len(counters) <= MAX_COUNTERS
    return counters


def _classification(
    same_cgroup: bool,
    same_keys: bool,
    regressed: Sequence[str],
    exit_code: int,
    oom_kill_delta: int,
) -> tuple[str, list[str]]:
    if not same_cgroup:
        return CGROUP_REPLACED, ["cgroup_replaced"]
    if not same_keys:
        return INVALID_SAMPLE, ["counter_keys_changed"]
    if regressed:
        return INVALID_SAMPLE, ["counter_regression"]
    if exit_code != OOM_EXIT_CODE:
        return NOT_EXIT_137, ["exit_code_not_137"]
    if oom_kill_delta > 0:
        return CGROUP_LOCAL_OOM_KILL, []
    return UNEXPLAINED_EXIT_137, ["oom_kill_not_incremented"]


def _evaluate(
    before: Mapping[str, int],
    after: Mapping[str, int],
    before_cgroup_id: str,
    after_cgroup_id: str,
    exit_code: int,
) -> dict[str, Any]:
    assert 1 <= len(before) <= MAX_COUNTERS and 1 <= len(after) <= MAX_COUNTERS
    assert "oom_kill" in before and "oom_kill" in after
    assert all(type(value) is int and value >= 0 for value in (*before.values(), *after.values()))
    assert type(exit_code) is int and 0 <= exit_code <= 255
    before_keys, after_keys = set(before), set(after)
    common_keys = sorted(before_keys & after_keys)
    regressed = sorted(key for key in common_keys if after[key] < before[key])
    deltas = {key: after[key] - before[key] for key in common_keys}
    same_cgroup = before_cgroup_id == after_cgroup_id
    same_keys = before_keys == after_keys
    oom_kill_delta = deltas["oom_kill"]
    classification, failures = _classification(
        same_cgroup, same_keys, regressed, exit_code, oom_kill_delta
    )
    return {
        "schema": SCHEMA,
        "ok": classification == CGROUP_LOCAL_OOM_KILL,
        "classification": classification,
        "exit_code": exit_code,
        "cgroup_id": {"before": before_cgroup_id, "after": after_cgroup_id},
        "counters": {"before": dict(sorted(before.items())), "after": dict(sorted(after.items()))},
        "counter_deltas": deltas,
        "oom_kill": {
            "before": before["oom_kill"],
            "after": after["oom_kill"],
            "delta": oom_kill_delta,
        },
        "checks": {
            "same_cgroup": same_cgroup,
            "same_counter_keys": same_keys,
            "counters_monotonic": same_keys and not regressed,
            "exit_137": exit_code == OOM_EXIT_CODE,
            "oom_kill_increased": oom_kill_delta > 0,
        },
        "regressed_counters": regressed,
        "missing_before": sorted(after_keys - before_keys),
        "missing_after": sorted(before_keys - after_keys),
        "failures": failures,
    }


def build_report(
    before: Path,
    after: Path,
    before_cgroup_id: str,
    after_cgroup_id: str,
    exit_code: int = OOM_EXIT_CODE,
) -> dict[str, Any]:
    assert isinstance(before, Path) and isinstance(after, Path)
    before_cgroup_id = _cgroup_id(before_cgroup_id)
    after_cgroup_id = _cgroup_id(after_cgroup_id)
    if type(exit_code) is not int or not 0 <= exit_code <= 255:
        raise ValueError("exit code must be an integer between 0 and 255")
    return _evaluate(
        _read_counters(before),
        _read_counters(after),
        before_cgroup_id,
        after_cgroup_id,
        exit_code,
    )


def format_text(report: Mapping[str, Any]) -> str:
    oom_kill = report["oom_kill"]
    cgroup_id = report["cgroup_id"]
    failures = ",".join(report["failures"]) or "none"
    return "\n".join(
        (
            f"classification={report['classification']} ok={str(report['ok']).lower()} "
            f"exit_code={report['exit_code']}",
            f"cgroup_id_before={cgroup_id['before']} cgroup_id_after={cgroup_id['after']}",
            f"oom_kill_before={oom_kill['before']} oom_kill_after={oom_kill['after']} "
            f"oom_kill_delta={oom_kill['delta']}",
            f"failures={failures}",
        )
    )


def _validate_output(out: Path | None, before: Path, after: Path) -> None:
    if out is not None and out.resolve() in (before.resolve(), after.resolve()):
        raise ValueError("--out must not overwrite an input snapshot")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        _validate_output(args.out, args.before, args.after)
        report = build_report(
            args.before,
            args.after,
            args.before_cgroup_id,
            args.after_cgroup_id,
            args.exit_code,
        )
        text = canon(report) if args.json else format_text(report)
        rendered = text + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
    except (OSError, ValueError, argparse.ArgumentTypeError) as exc:
        parser.error(str(exc))
    sys.stdout.write(rendered)
    return int(args.strict and not report["ok"])


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _write_counters(root: Path, name: str, oom_kill: int, maximum: int = 0) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / name
    path.write_text(f"low 0\nhigh 0\nmax {maximum}\noom 0\noom_kill {oom_kill}\n", encoding="utf-8")
    return path


def _dst_classifications(root: Path) -> None:
    before = _write_counters(root, "before.events", 4, 3)
    after = _write_counters(root, "after.events", 5, 4)
    confirmed = build_report(before, after, "1:100", "1:100")
    assert confirmed["ok"] and confirmed["classification"] == CGROUP_LOCAL_OOM_KILL
    assert confirmed["oom_kill"] == {"before": 4, "after": 5, "delta": 1}
    assert confirmed["counter_deltas"]["max"] == 1
    assert confirmed == build_report(before, after, "1:100", "1:100")
    unchanged = _evaluate(
        {"oom_kill": 4}, {"oom_kill": 4}, "1:100", "1:100", OOM_EXIT_CODE
    )
    assert not unchanged["ok"] and unchanged["classification"] == UNEXPLAINED_EXIT_137
    other_exit = build_report(before, after, "1:100", "1:100", 1)
    assert not other_exit["ok"] and other_exit["classification"] == NOT_EXIT_137


def _dst_rejections(root: Path) -> None:
    before = _write_counters(root, "before.events", 4, 3)
    after = _write_counters(root, "after.events", 5, 4)
    replaced = build_report(before, after, "1:100", "1:101")
    assert not replaced["ok"] and replaced["classification"] == CGROUP_REPLACED
    assert replaced["failures"] == ["cgroup_replaced"]
    regressed = _evaluate(
        {"max": 3, "oom_kill": 4}, {"max": 2, "oom_kill": 5}, "1:100", "1:100", OOM_EXIT_CODE
    )
    assert regressed["classification"] == INVALID_SAMPLE
    assert regressed["regressed_counters"] == ["max"]
    changed = _evaluate(
        {"max": 3, "oom_kill": 4}, {"oom_kill": 5}, "1:100", "1:100", OOM_EXIT_CODE
    )
    assert changed["classification"] == INVALID_SAMPLE
    assert changed["missing_after"] == ["max"] and not changed["checks"]["counters_monotonic"]


def _dst_cli(root: Path) -> None:
    before = _write_counters(root, "before.events", 0)
    after = _write_counters(root, "after.events", 1)
    base = (
        "--before", str(before), "--after", str(after),
        "--before-cgroup-id", "1:100", "--after-cgroup-id", "1:100",
    )
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "memory.events.local" in output and errors == ""
    code, output, errors = _capture(lambda: main((*base, "--strict", "--json")))
    assert code == 0 and errors == "" and json.loads(output)["classification"] == CGROUP_LOCAL_OOM_KILL
    out = root / "reports" / "unexplained.json"
    code, output, errors = _capture(lambda: main((*base, "--after", str(before), "--strict", "--json", "--out", str(out))))
    assert code == 1 and errors == "" and output == out.read_text(encoding="utf-8")
    assert json.loads(output)["classification"] == UNEXPLAINED_EXIT_137
    code, _, errors = _capture(lambda: main((*base, "--after", str(before), "--json")))
    assert code == 0 and errors == ""
    code, output, errors = _capture(lambda: main((*base, "--after-cgroup-id", "1:101", "--strict", "--json")))
    assert code == 1 and errors == "" and json.loads(output)["classification"] == CGROUP_REPLACED


def _dst_faults(root: Path) -> None:
    before = _write_counters(root, "before.events", 0)
    after = _write_counters(root, "after.events", 1)
    base = (
        "--before", str(before), "--after", str(after),
        "--before-cgroup-id", "1:100", "--after-cgroup-id", "1:100",
    )
    after.write_text("oom_kill 0\noom_kill 1\n", encoding="utf-8")
    code, _, errors = _capture(lambda: main(base))
    assert code == 2 and "duplicate counter oom_kill" in errors
    after.write_text("oom_kill 1\n", encoding="utf-8")
    with patch.object(Path, "open", side_effect=OSError("injected snapshot read failure")):
        code, _, errors = _capture(lambda: main(base))
    assert code == 2 and "injected snapshot read failure" in errors
    code, _, errors = _capture(lambda: main((*base, "--exit-code", "256")))
    assert code == 2 and "between 0 and 255" in errors
    original = before.read_text(encoding="utf-8")
    code, _, errors = _capture(lambda: main((*base, "--out", str(before))))
    assert code == 2 and "must not overwrite" in errors
    assert before.read_text(encoding="utf-8") == original


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_classifications(root / "classifications")
    _dst_rejections(root / "rejections")
    _dst_cli(root / "cli")
    _dst_faults(root / "faults")


if __name__ == "__main__":
    raise SystemExit(main())
