from __future__ import annotations

import argparse
import io
import json
import os
import random
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

from .rt_common import canon

SHM_PATH = "/dev/shm"


def _required_bytes(raw: str) -> int:
    if not raw.isascii() or not raw.isdecimal():
        raise argparse.ArgumentTypeError("must be a nonnegative decimal integer")
    return int(raw, 10)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_shm_budget",
        description="Check available bytes on /dev/shm inside the seat. This does not reserve space.",
        epilog=(
            "Run in the workload's mount namespace:\n"
            "  python -m repo_suites.seat_shm_budget --required-bytes 1073741824 --strict "
            "&& ./workload\n"
            "Exit codes: 0 sufficient (or insufficient without --strict), "
            "1 insufficient with --strict, 2 usage, probe, or output error."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--required-bytes", required=True, type=_required_bytes, metavar="N",
        help="minimum available bytes; equality is sufficient",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when space is insufficient")
    parser.add_argument("--out", type=Path, metavar="PATH", help="also copy stdout to this file")
    return parser


def build_report(required_bytes: int) -> dict[str, Any]:
    assert type(required_bytes) is int and required_bytes >= 0
    error = None
    try:
        stats = os.statvfs(SHM_PATH)
    except OSError as exc:
        error = str(exc)
        available_bytes = None
        status = "unavailable"
    else:
        available_bytes = stats.f_bavail * stats.f_frsize
        status = "sufficient" if available_bytes >= required_bytes else "insufficient"
    return {
        "path": SHM_PATH,
        "required_bytes": required_bytes,
        "available_bytes": available_bytes,
        "status": status,
        "ok": status == "sufficient",
        "error": error,
    }


def format_text(report: Mapping[str, Any]) -> str:
    available = report["available_bytes"]
    rendered_available = "null" if available is None else str(available)
    text = (
        f"path={report['path']} required_bytes={report['required_bytes']} "
        f"available_bytes={rendered_available} status={report['status']} "
        f"ok={str(report['ok']).lower()}"
    )
    return text if report["error"] is None else f"{text} error={report['error']}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = build_report(args.required_bytes)
    rendered = (canon(report) if args.json else format_text(report)) + "\n"
    try:
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered, encoding="utf-8")
        print(rendered, end="")
    except OSError as exc:
        parser.error(str(exc))
    if report["status"] == "unavailable":
        return 2
    return int(args.strict and not report["ok"])


def _dst_statvfs(blocks: int) -> os.statvfs_result:
    assert blocks >= 0
    return os.statvfs_result((4096, 512, blocks + 101, blocks + 67, blocks, 0, 0, 0, 0, 255))


def _dst_cli(
    args: Sequence[str], info: os.statvfs_result | OSError, *, probes: bool = True
) -> tuple[int, str, str]:
    from unittest.mock import patch

    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        patch.object(
            os, "statvfs", return_value=info, side_effect=info if isinstance(info, OSError) else None
        ) as probe,
        redirect_stdout(stdout),
        redirect_stderr(stderr),
    ):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    if probes:
        probe.assert_called_once_with("/dev/shm")
    else:
        probe.assert_not_called()
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_budgets() -> None:
    blocks = random.Random(20261207).randrange((1 << 53) + 1, 1 << 54)
    large = blocks * 512
    for available_blocks, required, status in (
        (0, 0, "sufficient"), (0, 1, "insufficient"),
        (3, 1535, "sufficient"), (3, 1536, "sufficient"), (3, 1537, "insufficient"),
        (blocks, large, "sufficient"), (blocks, large + 1, "insufficient"),
    ):
        args = ["--required-bytes", str(required), "--json"]
        info = _dst_statvfs(available_blocks)
        for flags in ([], ["--strict"]):
            code, output, errors = _dst_cli(args + flags, info)
            ok = status == "sufficient"
            assert code == int(bool(flags) and not ok) and errors == ""
            report = json.loads(output)
            assert report["path"] == "/dev/shm" and report["required_bytes"] == required
            assert report["available_bytes"] == available_blocks * 512
            assert report["status"] == status and report["ok"] is ok
            assert output == canon(report) + "\n"


def _dst_unavailable() -> None:
    fault = PermissionError("cannot read shared-memory capacity")
    for flags in ([], ["--strict"]):
        code, output, errors = _dst_cli(["--required-bytes", "0", "--json", *flags], fault)
        assert code == 2 and errors == ""
        report = json.loads(output)
        assert report["status"] == "unavailable" and report["ok"] is False
        assert report["available_bytes"] is None and report["error"] == str(fault)


def _dst_output(root: Path) -> None:
    for name, required, expected_code in (("short.json", 2561, 1), ("enough.txt", 2560, 0)):
        target = root / name
        args = ["--required-bytes", str(required), "--strict", "--out", str(target)]
        if target.suffix == ".json":
            args.append("--json")
        code, text, errors = _dst_cli(args, _dst_statvfs(5))
        assert code == expected_code and errors == "" and text == target.read_text(encoding="utf-8")
        if target.suffix == ".json":
            assert json.loads(text)["status"] == "insufficient"
        else:
            assert "status=sufficient" in text and "available_bytes=2560" in text
    code, text, errors = _dst_cli(["--required-bytes", "1", "--out", str(root)], _dst_statvfs(5))
    assert code == 2 and text == "" and errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_budgets()
    _dst_unavailable()
    info = _dst_statvfs(1)
    for args in ([], ["--required-bytes", "-1"], ["--required-bytes", "1.5"]):
        code, output, errors = _dst_cli(args, info, probes=False)
        assert code == 2 and output == "" and errors
    code, output, errors = _dst_cli(["--help"], info, probes=False)
    assert code == 0 and errors == "" and "--required-bytes" in output
    with tempfile.TemporaryDirectory(dir=root) as raw:
        _dst_output(Path(raw))


if __name__ == "__main__":
    raise SystemExit(main())
