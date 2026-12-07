from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from random import Random
from typing import Any, Literal, TypedDict
from unittest.mock import patch

from .rt_common import canon

PROBE_TIMEOUT_SECONDS = 10
Status = Literal["compatible", "incompatible", "connection_error", "invalid_response", "probe_error"]


class Report(TypedDict):
    status: Status
    requested: str
    minimum: str | None
    maximum: str | None
    reason: str


def _version(value: object) -> tuple[int, int] | None:
    if not isinstance(value, str) or len(value) > 32 or re.fullmatch(r"[0-9]+\.[0-9]+", value) is None:
        return None
    major, minor = value.split(".")
    return int(major), int(minor)


def _report(
    requested: str,
    status: Status,
    reason: str,
    minimum: str | None = None,
    maximum: str | None = None,
) -> Report:
    return {"status": status, "requested": requested, "minimum": minimum, "maximum": maximum, "reason": reason}


def _evaluate(requested: str, wanted: tuple[int, int], raw: bytes) -> Report:
    try:
        server = json.loads(raw)
    except (ValueError, RecursionError):
        return _report(requested, "invalid_response", "Docker did not return valid server JSON")
    if not isinstance(server, dict):
        return _report(requested, "invalid_response", "Docker did not return a server object")
    min_field = server.get("MinAPIVersion")
    max_field = server.get("ApiVersion")
    lower = _version(min_field)
    upper = _version(max_field)
    minimum = min_field if lower is not None else None
    maximum = max_field if upper is not None else None
    status: Status
    if lower is None or upper is None:
        status, reason = "invalid_response", "Docker server API range is missing or malformed"
    elif lower > upper:
        status, reason = "invalid_response", "Docker server API range is reversed"
    elif wanted < lower:
        status, reason = "incompatible", "Requested API version is below server minimum"
    elif wanted > upper:
        status, reason = "incompatible", "Requested API version is above server maximum"
    else:
        status, reason = "compatible", "Requested API version is inside server range"
    return _report(requested, status, reason, minimum, maximum)


def _probe(requested: str, wanted: tuple[int, int]) -> Report:
    env = os.environ.copy()
    env.pop("DOCKER_API_VERSION", None)
    try:
        result = subprocess.run(
            ["docker", "version", "--format", "{{json .Server}}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=PROBE_TIMEOUT_SECONDS,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return _report(requested, "connection_error", "Docker server version probe timed out")
    except OSError as exc:
        return _report(requested, "probe_error", f"Could not execute Docker CLI: {exc.strerror or 'OS error'}")
    if result.returncode != 0:
        return _report(requested, "connection_error", f"Could not query Docker daemon (docker version exit {result.returncode})")
    return _evaluate(requested, wanted, result.stdout)


def _render(report: Report) -> str:
    return "\n".join((
        f"Docker API range: {report['status']}",
        f"requested: {report['requested']}",
        f"minimum: {report['minimum'] or 'unknown'}",
        f"maximum: {report['maximum'] or 'unknown'}",
        report["reason"],
    ))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.docker_api_range_check",
        description="Check a requested Docker API version against the active server's supported range.",
    )
    parser.add_argument("--api-version", metavar="MAJOR.MINOR", help="requested API version (default: DOCKER_API_VERSION)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if incompatible, 2 if unknown")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    requested = args.api_version if args.api_version is not None else os.environ.get("DOCKER_API_VERSION")
    if requested is None:
        parser.error("specify --api-version or set DOCKER_API_VERSION")
    wanted = _version(requested)
    if wanted is None:
        parser.error("requested API version must be MAJOR.MINOR")
    report = _probe(requested, wanted)
    text = (canon(report) if args.json else _render(report)) + "\n"
    try:
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    except OSError as exc:
        parser.error(str(exc))
    if not args.strict or report["status"] == "compatible":
        return 0
    return 1 if report["status"] == "incompatible" else 2


type _Outcome = subprocess.CompletedProcess[bytes] | Exception


def _dst_server(minimum: str, maximum: str) -> subprocess.CompletedProcess[bytes]:
    raw = canon({"MinAPIVersion": minimum, "ApiVersion": maximum}).encode()
    return subprocess.CompletedProcess([], 0, raw, None)


def _dst_capture(
    args: tuple[str, ...], response: _Outcome | None, pin: str | None = None,
) -> tuple[int, str, str]:
    settings = {
        "DOCKER_HOST": "tcp://docker.invalid:2376", "DOCKER_CONTEXT": "fixture",
        "DOCKER_TLS_VERIFY": "1", "DOCKER_CERT_PATH": "/fixture/certs",
    }
    expected = settings.copy()
    if pin is not None:
        settings["DOCKER_API_VERSION"] = pin
    output, errors = io.StringIO(), io.StringIO()

    def fake(command: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert response is not None
        assert tuple(command) == ("docker", "version", "--format", "{{json .Server}}")
        assert kwargs["env"] == expected and 0 < kwargs["timeout"] <= 60
        assert not kwargs.get("shell", False)
        if isinstance(response, Exception):
            raise response
        return response

    with (
        patch.object(os, "environ", settings),
        patch.object(subprocess, "run", side_effect=fake) as calls,
        redirect_stdout(output),
        redirect_stderr(errors),
    ):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    assert calls.call_count == int(response is not None)
    assert settings.get("DOCKER_API_VERSION") == pin
    return code, output.getvalue(), errors.getvalue()


def _dst_report(
    requested: str, response: _Outcome, status: Status, bounds: tuple[str | None, str | None],
) -> None:
    for strict in (False, True):
        args = ("--api-version", requested, "--json") + (("--strict",) if strict else ())
        code, raw, errors = _dst_capture(args, response, pin="9.99")
        expected = {"compatible": 0, "incompatible": 1}.get(status, 2) if strict else 0
        assert code == expected and not errors
        data = json.loads(raw)
        assert data["status"] == status and data["requested"] == requested
        assert (data["minimum"], data["maximum"]) == bounds
        assert data["reason"] and raw == canon(data) + "\n"


def _dst_ranges() -> None:
    rng = Random(631)
    for major, low, high in ((1, 9, 100), (2, 24, 24), (12, 42, 53)):
        bounds = f"{major}.{low}", f"{major}.{high}"
        server = _dst_server(*bounds)
        for minor in (low, rng.randint(low, high), high):
            _dst_report(f"{major}.{minor}", server, "compatible", bounds)
        for minor in (low - 1, high + 1):
            _dst_report(f"{major}.{minor}", server, "incompatible", bounds)
    bounds = "1.200", "2.1"
    server = _dst_server(*bounds)
    _dst_report("1.999", server, "compatible", bounds)
    _dst_report("2.0", server, "compatible", bounds)
    _dst_report("0.999", server, "incompatible", bounds)


def _dst_failures() -> None:
    for raw, bounds in (
        (b"\xff", (None, None)),
        (b"null", (None, None)),
        (b'{"ApiVersion":"1.25"}', (None, "1.25")),
        (b'{"ApiVersion":1.25,"MinAPIVersion":"1.12"}', ("1.12", None)),
        (b'{"ApiVersion":"1.9","MinAPIVersion":"1.10"}', ("1.10", "1.9")),
    ):
        _dst_report("1.99", subprocess.CompletedProcess([], 0, raw, None), "invalid_response", bounds)
    partial = _dst_server("1.12", "1.25").stdout
    failure = subprocess.CompletedProcess([], 1, partial, b"cannot connect to the Docker daemon")
    _dst_report("1.99", failure, "connection_error", (None, None))
    _dst_report("1.99", subprocess.TimeoutExpired("docker", 10), "connection_error", (None, None))
    _dst_report("1.99", FileNotFoundError("docker"), "probe_error", (None, None))


def _dst_cli(root: Path) -> None:
    for args, pin in (((), None), ((), "bad"), (("--api-version", "1.2.3"), "1.42")):
        code, raw, errors = _dst_capture(args, None, pin)
        assert code == 2 and not raw and errors
    code, raw, errors = _dst_capture(("--help",), None)
    assert code == 0 and not errors
    assert all(flag in raw for flag in ("--api-version", "--strict", "--json", "--out"))
    response = _dst_server("1.24", "1.42")
    code, raw, errors = _dst_capture(("--strict", "--json"), response, pin="1.30")
    assert code == 0 and not errors and json.loads(raw)["requested"] == "1.30"
    code, raw, errors = _dst_capture(("--api-version", "1.30", "--strict"), response, pin="bad")
    assert code == 0 and not errors
    assert all(value in raw for value in ("1.24", "1.30", "1.42", "compatible"))
    with tempfile.TemporaryDirectory(dir=root) as directory:
        path = Path(directory) / "reports" / "report.json"
        args = ("--api-version", "1.43", "--json", "--out", str(path), "--strict")
        code, raw, errors = _dst_capture(args, response)
        assert code == 1 and not errors and json.loads(raw)["status"] == "incompatible"
        assert path.read_bytes() == raw.encode("utf-8")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_ranges()
    _dst_failures()
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
