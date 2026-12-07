from __future__ import annotations

import argparse
import json
import resource
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import TypedDict
from unittest.mock import patch

from .rt_common import canon


class LimitReport(TypedDict):
    schema: int
    required_bytes: int
    soft_limit_bytes: int | None
    ok: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_file_size_limit",
        description="Run inside the seat to check its soft per-file size limit without creating an artifact.",
        epilog="Checks RLIMIT_FSIZE only, not free space, filesystem limits, or write permissions.",
    )
    parser.add_argument("--required-bytes", required=True, type=int, metavar="N",
                        help="required final size of one artifact in bytes (0 or greater)")
    parser.add_argument("--strict", action="store_true", help="exit 1 if the artifact exceeds the limit")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON (null means unlimited)")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def build_report(required_bytes: int) -> LimitReport:
    assert type(required_bytes) is int and required_bytes >= 0
    soft, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
    limit = None if soft == resource.RLIM_INFINITY else soft
    assert limit is None or limit >= 0
    return {
        "schema": 1,
        "required_bytes": required_bytes,
        "soft_limit_bytes": limit,
        "ok": limit is None or required_bytes <= limit,
    }


def format_text(report: LimitReport) -> str:
    limit = report["soft_limit_bytes"]
    soft = "unlimited" if limit is None else f"{limit} bytes"
    verdict = "fits" if report["ok"] else "exceeds limit"
    return f"RLIMIT_FSIZE: {verdict} (required: {report['required_bytes']} bytes; soft limit: {soft})"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.required_bytes < 0:
        parser.error("--required-bytes must be nonnegative")
    try:
        report = build_report(args.required_bytes)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_call(*argv: str) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_limits() -> None:
    rng = Random(4299)
    for soft in (0, 1, 4096, rng.randrange(2**53, 2**62)):
        with patch.object(resource, "getrlimit", return_value=(soft, resource.RLIM_INFINITY)):
            for delta in (-1, 0, 1):
                required = max(0, soft + delta)
                code, text, errors = _dst_call("--required-bytes", str(required), "--json", "--strict")
                report = json.loads(text)
                assert (code, errors) == (int(delta > 0), "")
                assert report["required_bytes"] == required and report["soft_limit_bytes"] == soft
                assert report["ok"] is (delta <= 0)
    with patch.object(resource, "getrlimit", return_value=(0, 1)):
        code, text, errors = _dst_call("--required-bytes", "1")
        assert code == 0 and "exceeds limit" in text and errors == ""
    infinity = resource.RLIM_INFINITY
    with patch.object(resource, "getrlimit", return_value=(infinity, infinity)) as probe:
        code, text, errors = _dst_call("--required-bytes", str(2**80), "--strict", "--json")
        probe.assert_called_once_with(resource.RLIMIT_FSIZE)
    expected = {"schema": 1, "required_bytes": 2**80, "soft_limit_bytes": None, "ok": True}
    assert (code, text, errors) == (0, canon(expected) + "\n", "")


def _dst_cli(root: Path) -> None:
    code, text, errors = _dst_call("--help")
    assert code == 0 and "--required-bytes" in text and errors == ""
    for argv in ((), ("--required-bytes", "-1"), ("--required-bytes", "1.5")):
        code, text, errors = _dst_call(*argv)
        assert code == 2 and text == "" and "--required-bytes" in errors
    with patch.object(resource, "getrlimit", side_effect=OSError("injected limit read failure")):
        code, text, errors = _dst_call("--required-bytes", "0", "--json")
        assert code == 2 and text == "" and "injected limit read failure" in errors
    with TemporaryDirectory(dir=root) as scratch:
        target = Path(scratch) / "nested" / "report.json"
        with patch.object(resource, "getrlimit", return_value=(7, 100)):
            argv = ("--required-bytes", "8", "--json", "--strict", "--out")
            assert _dst_call(*argv, str(target)) == (1, "", "")
            report = {"schema": 1, "required_bytes": 8, "soft_limit_bytes": 7, "ok": False}
            assert target.read_text(encoding="utf-8") == canon(report) + "\n"
            code, text, errors = _dst_call(*argv, scratch)
            assert code == 2 and text == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_limits()
    _dst_cli(root)
    soft, _ = resource.getrlimit(resource.RLIMIT_FSIZE)
    report = build_report(0)
    assert report["soft_limit_bytes"] == (None if soft == resource.RLIM_INFINITY else soft)
    assert report["ok"]


if __name__ == "__main__":
    raise SystemExit(main())
