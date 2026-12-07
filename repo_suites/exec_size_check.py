from __future__ import annotations

import argparse
import io
import json
import random
import sys
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA = 1
DEFAULT_ARG_MAX = 2_097_152
DEFAULT_MAX_STRING_BYTES = 131_072
DEFAULT_POINTER_SIZE = 8
MAX_STRINGS = 1_000_000


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.exec_size_check",
        description="Check Linux exec string and total argv/environment byte limits without echoing values.",
    )
    parser.add_argument(
        "--arg",
        action="append",
        default=[],
        metavar="STRING",
        help="add one argv string, including argv[0]; repeat in launch order",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="add one environment string; repeat as needed",
    )
    parser.add_argument("--arg-max", type=_positive_int, default=DEFAULT_ARG_MAX, help="total byte limit")
    parser.add_argument(
        "--max-string-bytes",
        type=_positive_int,
        default=DEFAULT_MAX_STRING_BYTES,
        help="per-string byte limit, including its NUL terminator",
    )
    parser.add_argument("--pointer-size", type=int, choices=(4, 8), default=DEFAULT_POINTER_SIZE)
    parser.add_argument("--strict", action="store_true", help="exit 1 when a limit is exceeded")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _measure_strings(
    values: Sequence[str], kind: str, max_string_bytes: int
) -> tuple[int, int, list[dict[str, Any]]]:
    if len(values) > MAX_STRINGS:
        raise ValueError(f"{kind} has too many strings")
    total = 0
    largest = 0
    violations: list[dict[str, Any]] = []
    for index, value in enumerate(values):
        if "\0" in value:
            raise ValueError(f"{kind} string {index} contains an embedded NUL")
        try:
            size = len(value.encode("utf-8")) + 1
        except UnicodeEncodeError as exc:
            raise ValueError(f"{kind} string {index} is not valid UTF-8") from exc
        total += size
        largest = max(largest, size)
        if size > max_string_bytes:
            violations.append({
                "kind": "single_string",
                "string_kind": kind,
                "index": index,
                "bytes": size,
                "limit": max_string_bytes,
            })
    return total, largest, violations


def measure_launch(
    argv: Sequence[str],
    env: Sequence[str] = (),
    *,
    arg_max: int = DEFAULT_ARG_MAX,
    max_string_bytes: int = DEFAULT_MAX_STRING_BYTES,
    pointer_size: int = DEFAULT_POINTER_SIZE,
) -> dict[str, Any]:
    assert type(arg_max) is int and arg_max > 0
    assert type(max_string_bytes) is int and max_string_bytes > 0
    assert pointer_size in (4, 8)
    argv_bytes, argv_largest, violations = _measure_strings(argv, "argv", max_string_bytes)
    env_bytes, env_largest, env_violations = _measure_strings(env, "env", max_string_bytes)
    violations.extend(env_violations)
    pointer_bytes = (len(argv) + len(env) + 2) * pointer_size
    total_bytes = argv_bytes + env_bytes + pointer_bytes
    if total_bytes > arg_max:
        violations.append({"kind": "total_argv_env", "bytes": total_bytes, "limit": arg_max})
    assert total_bytes >= pointer_bytes >= 2 * pointer_size
    return {
        "schema": SCHEMA,
        "ok": not violations,
        "argv_count": len(argv),
        "env_count": len(env),
        "argv_string_bytes": argv_bytes,
        "env_string_bytes": env_bytes,
        "string_bytes": argv_bytes + env_bytes,
        "pointer_bytes": pointer_bytes,
        "total_bytes": total_bytes,
        "largest_string_bytes": max(argv_largest, env_largest),
        "limits": {
            "arg_max": arg_max,
            "max_string_bytes": max_string_bytes,
            "pointer_size": pointer_size,
        },
        "violations": violations,
    }


def format_text(report: Mapping[str, Any]) -> str:
    limits = report["limits"]
    lines = [
        f"ok={report['ok']} argv_count={report['argv_count']} env_count={report['env_count']}",
        f"argv_string_bytes={report['argv_string_bytes']} env_string_bytes={report['env_string_bytes']}",
        f"string_bytes={report['string_bytes']} pointer_bytes={report['pointer_bytes']} "
        f"total_bytes={report['total_bytes']}",
        f"largest_string_bytes={report['largest_string_bytes']} "
        f"arg_max={limits['arg_max']} max_string_bytes={limits['max_string_bytes']} "
        f"pointer_size={limits['pointer_size']}",
    ]
    for violation in report["violations"]:
        if violation["kind"] == "single_string":
            lines.append(
                f"violation=single_string string_kind={violation['string_kind']} "
                f"index={violation['index']} bytes={violation['bytes']} limit={violation['limit']}"
            )
        else:
            assert violation["kind"] == "total_argv_env"
            lines.append(
                f"violation=total_argv_env bytes={violation['bytes']} limit={violation['limit']}"
            )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        sys.stdout.write(rendered + "\n")
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = measure_launch(
            args.arg,
            args.env,
            arg_max=args.arg_max,
            max_string_bytes=args.max_string_bytes,
            pointer_size=args.pointer_size,
        )
        return _emit(args, report)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Any) -> tuple[int, str, str]:
    output = io.StringIO()
    errors = io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    assert type(code) is int
    return code, output.getvalue(), errors.getvalue()


def _dst_boundaries() -> None:
    report = measure_launch(("tool", "é", "漢", "🙂"), ("NAME=雪",))
    assert report["argv_string_bytes"] == 5 + 3 + 4 + 5
    assert report["env_string_bytes"] == 9
    assert report["pointer_bytes"] == 7 * DEFAULT_POINTER_SIZE
    assert report["total_bytes"] == report["string_bytes"] + report["pointer_bytes"]
    exact = "x" * (DEFAULT_MAX_STRING_BYTES - 1)
    assert measure_launch((exact,))["ok"]
    exceeded = measure_launch((exact + "x",))
    assert not exceeded["ok"] and exceeded["largest_string_bytes"] == DEFAULT_MAX_STRING_BYTES + 1
    assert exceeded["violations"] == [{
        "kind": "single_string",
        "string_kind": "argv",
        "index": 0,
        "bytes": DEFAULT_MAX_STRING_BYTES + 1,
        "limit": DEFAULT_MAX_STRING_BYTES,
    }]
    baseline = measure_launch(("a",), ("B=c",), pointer_size=4)
    assert baseline["pointer_bytes"] == 16
    assert measure_launch(("a",), ("B=c",), pointer_size=4, arg_max=baseline["total_bytes"])["ok"]
    over = measure_launch(("a",), ("B=c",), pointer_size=4, arg_max=baseline["total_bytes"] - 1)
    assert over["violations"] == [{
        "kind": "total_argv_env", "bytes": baseline["total_bytes"], "limit": baseline["total_bytes"] - 1,
    }]


def _dst_seeded() -> None:
    rng = random.Random(20261207)
    alphabet = ("a", "Z", "0", "é", "漢", "🙂")
    for case in range(48):
        argv = tuple(
            "".join(rng.choice(alphabet) for _ in range(rng.randrange(24)))
            for _ in range(rng.randrange(8))
        )
        env = tuple(
            "".join(rng.choice(alphabet) for _ in range(rng.randrange(24)))
            for _ in range(rng.randrange(6))
        )
        report = measure_launch(argv, env, pointer_size=4 if case % 2 else 8)
        expected_strings = sum(len(value.encode("utf-8")) + 1 for value in (*argv, *env))
        expected_pointers = (len(argv) + len(env) + 2) * report["limits"]["pointer_size"]
        assert report["string_bytes"] == expected_strings
        assert report["pointer_bytes"] == expected_pointers
        assert report["total_bytes"] == expected_strings + expected_pointers
        assert report["ok"] == (not report["violations"])


def _dst_privacy_and_faults(root: Path) -> None:
    secret_arg = "launch-é-漢-🙂-do-not-print"
    secret_env = "TOKEN=env-secret-do-not-print"
    selected = ("--arg", secret_arg, "--env", secret_env, "--strict", "--json")
    code, output, errors = _capture(lambda: main((*selected, "--arg-max", "1")))
    assert code == 1 and errors == ""
    report = json.loads(output)
    assert not report["ok"] and output == canon(report) + "\n"
    assert secret_arg not in output and secret_env not in output
    code, text, errors = _capture(lambda: main(("--arg", secret_arg, "--env", secret_env, "--arg-max", "1")))
    assert code == 0 and errors == "" and "violation=total_argv_env" in text
    assert secret_arg not in text and secret_env not in text
    code, output, errors = _capture(lambda: main((*selected, "--max-string-bytes", "4")))
    assert code == 1 and errors == "" and json.loads(output)["violations"][0]["kind"] == "single_string"
    assert secret_arg not in output and secret_env not in output
    with patch.object(Path, "write_text", side_effect=OSError("injected write failure")):
        code, output, errors = _capture(lambda: main((*selected, "--out", str(root / "fault.json"))))
    assert code == 2 and output == "" and "injected write failure" in errors
    assert secret_arg not in errors and secret_env not in errors


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(option in output for option in ("--arg", "--env", "--arg-max", "--json", "--strict", "--out"))
    target = root / "nested" / "exec-size.json"
    selected = ("--arg", "tool", "--arg", "payload", "--env", "KEY=value", "--json", "--strict")
    code, output, errors = _capture(lambda: main((*selected, "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    stored = target.read_text(encoding="utf-8")
    assert json.loads(stored)["ok"] and stored == canon(json.loads(stored)) + "\n"
    for invalid in (("--arg-max", "0"), ("--max-string-bytes", "-1"), ("--pointer-size", "3")):
        code, output, errors = _capture(lambda invalid=invalid: main(invalid))
        assert code == 2 and output == "" and "error:" in errors
    args = build_parser().parse_args(())
    assert args.arg == [] and args.env == [] and args.out is None
    assert args.arg_max == DEFAULT_ARG_MAX and args.max_string_bytes == DEFAULT_MAX_STRING_BYTES
    assert args.pointer_size == DEFAULT_POINTER_SIZE and not args.strict and not args.json


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_boundaries()
    _dst_seeded()
    _dst_privacy_and_faults(root)
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
