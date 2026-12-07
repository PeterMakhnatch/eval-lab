from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from .rt_common import canon

type Runner = Callable[[tuple[str, ...], int], subprocess.CompletedProcess[bytes]]
type Docker = Callable[[tuple[str, ...]], bytes]
DOCKER_ERRORS = (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError)
MAX_TIMEOUT = 120


def _image_ref(raw: str) -> str:
    if not re.fullmatch(r"(?!-)[!-~]{1,512}", raw):
        raise argparse.ArgumentTypeError("expected a local Docker image name, ID, or digest")
    return raw


def _timeout_seconds(raw: str) -> int:
    if not re.fullmatch(r"[0-9]{1,3}", raw) or not 1 <= int(raw) <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"expected 1 to {MAX_TIMEOUT} seconds")
    return int(raw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.container_log_readback",
        description="Check the container exit code and read its marker back from Docker logs.",
    )
    parser.add_argument(
        "--image", type=_image_ref, default="busybox:latest",
        help="local image with /bin/echo (default: %(default)s); never pull",
    )
    parser.add_argument(
        "--timeout", type=_timeout_seconds, default=10, metavar="SECONDS",
        help=f"time limit per Docker command, 1 to {MAX_TIMEOUT} seconds (default: %(default)s)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="require exit 0, the marker, and cleanup")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _run(argv: tuple[str, ...], timeout: int) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False)


def _failure(phase: str, exc: OSError | subprocess.SubprocessError) -> str:
    if isinstance(exc, subprocess.CalledProcessError):
        detail = (exc.stderr or b"")[:400].decode("utf-8", errors="replace")
        return f"docker {phase} exited {exc.returncode}: {' '.join(detail.split())}".rstrip(": ")
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"docker {phase} timed out after {exc.timeout} seconds"
    return f"docker {phase}: {exc}"


def _observe(report: dict[str, Any], cid: str, docker: Docker) -> None:
    phase = "start"
    try:
        docker((phase, cid))
        phase = "wait"
        output = docker((phase, cid)).strip()
        if not re.fullmatch(rb"(?:0|[1-9][0-9]{0,2})", output) or int(output) > 255:
            report["detail"] = "docker wait did not return a valid process exit code"
            return
        report["process_exit"] = int(output)
        phase = "logs"
        output = docker((phase, "--tail", "1", cid))
        matched = output == report["marker"].encode("ascii") + b"\n"
        report["log_status"] = "matched" if matched else "missing"
    except DOCKER_ERRORS as exc:
        report["detail"] = _failure(phase, exc)
        if phase != "logs":
            return
        report["log_status"] = "unreadable"
    if report["process_exit"] != 0:
        report["status"] = "process_failed"
    elif report["log_status"] == "matched":
        report["status"] = "verified"
    else:
        report["status"] = "no_log_evidence"


def _probe(image: str, timeout: int, nonce: str, run: Runner) -> dict[str, Any]:
    assert 1 <= timeout <= MAX_TIMEOUT and re.fullmatch(r"[0-9a-f]{32}", nonce)
    marker = "repo-suites-log-" + nonce
    name = "repo-suites-readback-" + nonce
    report: dict[str, Any] = {
        "ok": False, "status": "probe_error", "process_exit": None, "log_status": "not_read",
        "cleanup": "unknown", "image": image, "marker": marker, "container": name,
    }

    def docker(command: tuple[str, ...]) -> bytes:
        result = run(("docker", *command), timeout)
        result.check_returncode()
        return result.stdout

    try:
        raw_id = docker((
            "create", "--pull=never", "--network=none", "--no-healthcheck", "--name", name,
            "--read-only", "--entrypoint", "/bin/echo", "--", image, marker,
        )).strip()
    except DOCKER_ERRORS as exc:
        report["detail"] = _failure("create", exc)
        if isinstance(exc, FileNotFoundError):
            report["cleanup"] = "not_created"
        return report
    if not re.fullmatch(rb"[0-9a-f]{64}", raw_id):
        report["detail"] = "docker create did not return a full container ID; inspect the reported name"
        return report
    cid = raw_id.decode("ascii")
    try:
        _observe(report, cid, docker)
    finally:
        try:
            docker(("rm", "-f", "-v", cid))
        except DOCKER_ERRORS as exc:
            report["cleanup"] = "unknown" if isinstance(exc, subprocess.TimeoutExpired) else "failed"
            report["cleanup_detail"] = _failure("rm", exc)
        else:
            report["cleanup"] = "removed"
    report["ok"] = report["status"] == "verified" and report["cleanup"] == "removed"
    return report


def _format_text(report: dict[str, Any]) -> str:
    code = report["process_exit"]
    lines = [
        f"Container log readback: {report['status']}",
        f"image={report['image']} process_exit={code if code is not None else 'unknown'}",
        f"log_status={report['log_status']} cleanup={report['cleanup']}",
        f"marker={report['marker']} container={report['container']}",
    ]
    for key in ("detail", "cleanup_detail"):
        if key in report:
            lines.append(f"{key}={report[key]}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = _probe(args.image, args.timeout, uuid4().hex, _run)
    text = canon(report) if args.json else _format_text(report)
    if args.out is None:
        print(text)
    else:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        except OSError as exc:
            parser.error(str(exc))
    return int(args.strict and not report["ok"])


class _SimDocker:
    def __init__(self, fault: str, seed: int, image: str, timeout: int) -> None:
        self.fault = fault
        self.cid = random.Random(seed).randbytes(32).hex()
        self.image = image
        self.timeout = timeout
        self.state = "absent"
        self.emitted = b""

    def __call__(self, argv: tuple[str, ...], timeout: int) -> subprocess.CompletedProcess[bytes]:
        assert argv[0] == "docker" and self.timeout == timeout
        op = argv[1]
        if op == "create":
            assert self.state == "absent"
            assert "--pull=never" in argv and "--network=none" in argv and "--rm" not in argv
            assert argv[argv.index("--entrypoint") + 1] == "/bin/echo" and argv[-2] == self.image
            if self.fault == "missing_docker":
                raise FileNotFoundError("docker")
            self.state = "created"
            self.emitted = argv[-1].encode("ascii") + b"\n"
            if self.fault == "create_timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            cid = self.cid[:12] if self.fault == "invalid_id" else self.cid
            return subprocess.CompletedProcess(argv, 0, cid.encode() + b"\n", b"")
        assert argv[-1] == self.cid
        if op == "start":
            assert self.state == "created" and argv[2:] == (self.cid,)
            if self.fault == "start_failed":
                return subprocess.CompletedProcess(argv, 1, b"", b"cannot start")
            self.state = "started"
            return subprocess.CompletedProcess(argv, 0, self.emitted, b"")
        if op == "wait":
            assert self.state == "started"
            if self.fault == "wait_timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            self.state = "exited"
            output = b"23\n" if self.fault.startswith("process") else b"0\n"
            if self.fault == "invalid_wait":
                output = b"256\n"
            return subprocess.CompletedProcess(argv, int(self.fault == "wait_failed"), output, b"")
        if op == "logs":
            assert self.state == "exited" and argv[2:-1] == ("--tail", "1")
            self.state = "read"
            if self.fault == "logs_timeout":
                raise subprocess.TimeoutExpired(argv, timeout)
            output = {"empty": b"", "stale": b"prior marker\n", "partial": b"x" + self.emitted,
                      "stderr_only": b""}.get(self.fault, self.emitted)
            code = int(self.fault in ("logs_error", "process_logs_error"))
            return subprocess.CompletedProcess(argv, code, output, self.emitted)
        assert op == "rm" and self.state in ("created", "started", "exited", "read")
        assert "-f" in argv and "-v" in argv
        if self.fault == "cleanup_timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        if self.fault == "cleanup_fail":
            return subprocess.CompletedProcess(argv, 1, b"", b"cannot remove")
        self.state = "removed"
        return subprocess.CompletedProcess(argv, 0, b"", b"")


def _dst_cli(root: Path) -> None:
    from unittest.mock import patch
    from uuid import UUID

    image = "local-registry:5000/probe:v2"
    args = ("--image", image, "--timeout", "7")
    rng = random.Random(17)
    markers: set[str] = set()
    with TemporaryDirectory(dir=root) as raw:
        target = Path(raw) / "nested" / "report.json"
        for fault, flags, expected in (
            ("ok", ("--strict", "--json"), 0),
            ("empty", ("--json", "--strict", "--out", str(target)), 1),
            ("process", (), 0),
            ("cleanup_fail", ("--strict",), 1),
        ):
            fake = _SimDocker(fault, 11, image, 7)
            stream = StringIO()
            with (
                patch(f"{__name__}._run", fake),
                patch(f"{__name__}.uuid4", return_value=UUID(int=rng.getrandbits(128))),
                redirect_stdout(stream),
            ):
                assert main((*args, *flags)) == expected
            text = stream.getvalue()
            if "--out" in flags:
                assert not text
                text = target.read_text(encoding="utf-8")
            if "--json" in flags:
                report = json.loads(text)
                assert text == canon(report) + "\n"
                assert report["status"] == ("verified" if fault == "ok" else "no_log_evidence")
            else:
                assert ("process_failed" if fault == "process" else "cleanup=failed") in text
            marker = fake.emitted.decode().rstrip("\n")
            assert marker in text and marker not in markers
            markers.add(marker)
    for options, code in (
        (("--help",), 0), (("--timeout", "0"), 2), (("--timeout", "121"), 2),
        (("--image=",), 2), (("--image=-d",), 2), (("--image", "bad\nimage"), 2),
    ):
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            try:
                main(options)
            except SystemExit as exc:
                assert exc.code == code
            else:
                raise AssertionError(options)
        assert ("--strict" if code == 0 else "error:") in stream.getvalue()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    scenarios = (
        ("ok", "verified", 0, "matched", "removed"),
        ("process", "process_failed", 23, "matched", "removed"),
        ("process_logs_error", "process_failed", 23, "unreadable", "removed"),
        ("empty", "no_log_evidence", 0, "missing", "removed"),
        ("stale", "no_log_evidence", 0, "missing", "removed"),
        ("partial", "no_log_evidence", 0, "missing", "removed"),
        ("stderr_only", "no_log_evidence", 0, "missing", "removed"),
        ("logs_error", "no_log_evidence", 0, "unreadable", "removed"),
        ("logs_timeout", "no_log_evidence", 0, "unreadable", "removed"),
        ("invalid_id", "probe_error", None, "not_read", "unknown"),
        ("create_timeout", "probe_error", None, "not_read", "unknown"),
        ("missing_docker", "probe_error", None, "not_read", "not_created"),
        ("start_failed", "probe_error", None, "not_read", "removed"),
        ("invalid_wait", "probe_error", None, "not_read", "removed"),
        ("wait_failed", "probe_error", None, "not_read", "removed"),
        ("wait_timeout", "probe_error", None, "not_read", "removed"),
        ("cleanup_fail", "verified", 0, "matched", "failed"),
        ("cleanup_timeout", "verified", 0, "matched", "unknown"),
    )
    rng = random.Random(20261207)
    for scenario, status, code, logs, cleanup in scenarios:
        nonce = rng.randbytes(16).hex()
        fake = _SimDocker(scenario, rng.getrandbits(32), "busybox:latest", 7)
        report = _probe(fake.image, fake.timeout, nonce, fake)
        assert report["image"] == fake.image and report["marker"] == "repo-suites-log-" + nonce
        assert (report["status"], report["process_exit"], report["log_status"], report["cleanup"]) == (
            status, code, logs, cleanup
        ), (scenario, report)
        assert report["ok"] == (scenario == "ok")
        assert (fake.state == "removed") == (cleanup == "removed")
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
