from __future__ import annotations

import argparse
import json
import os
import random
import re
import signal
import socket
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple, TypedDict
from unittest.mock import patch

from .rt_common import canon
from .spec import RESERVED_SEATS, SEAT_RE, SOLO_SEAT

MAX_SEATS = 8
MAX_TASK_BYTES = 1 << 20
MAX_REPLY_BYTES = 4096
DNS_STATUSES = frozenset(("resolved", "unknown_name", "temporary_failure", "no_address", "resolver_error"))
SEAT_PROBE = """\
import json
import os
import signal
import socket
import sys
from urllib.parse import urlsplit


def probe(raw):
    if not 0 < len(raw) <= 8192 or any(c.isspace() or not c.isprintable() for c in raw):
        return None, "invalid_config"
    try:
        url = urlsplit(raw)
        host = url.hostname
        if url.scheme not in ("http", "https") or not host or len(host) > 254:
            return None, "invalid_config"
        if url.port is None and url.netloc.endswith(":"):
            return None, "invalid_config"
    except ValueError:
        return None, "invalid_config"
    try:
        records = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        if exc.errno == socket.EAI_NONAME:
            return host, "unknown_name"
        if exc.errno == socket.EAI_AGAIN:
            return host, "temporary_failure"
        if hasattr(socket, "EAI_NODATA") and exc.errno == socket.EAI_NODATA:
            return host, "no_address"
        return host, "resolver_error"
    except UnicodeError:
        return None, "invalid_config"
    except OSError:
        return host, "resolver_error"
    return host, "resolved" if records else "no_address"


signal.alarm(int(sys.argv[1]))
print(json.dumps(probe(os.environ.get("RS_URL", ""))))
"""


class SeatResult(TypedDict):
    seat: str
    hostname: str | None
    status: str


class Report(TypedDict):
    ok: bool
    seats: list[SeatResult]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_dns_probe",
        description="Resolve each running seat's RS_URL hostname without connecting to the hub.",
        epilog="A resolved name does not establish hub reachability. No hub connection is attempted.",
        allow_abbrev=False,
    )
    parser.add_argument("--task-dir", type=Path, required=True, help="generated task directory containing task.toml")
    parser.add_argument("--project", required=True, help="running Docker Compose project for that task")
    parser.add_argument("--timeout", type=int, default=5, metavar="SEC", help="per-seat deadline, 1..60 seconds (default: 5)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every seat resolves its hub hostname")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _seats(task_dir: Path) -> list[str]:
    with (task_dir / "task.toml").open("rb") as stream:
        raw = stream.read(MAX_TASK_BYTES + 1)
    if len(raw) > MAX_TASK_BYTES:
        raise ValueError("task.toml exceeds the size limit")
    agents = tomllib.loads(raw.decode("utf-8")).get("agents")
    if not isinstance(agents, dict) or not 1 <= len(agents) <= MAX_SEATS:
        raise ValueError(f"expected 1..{MAX_SEATS} seats under [agents] in task.toml")
    for name, config in agents.items():
        if not SEAT_RE.fullmatch(name) or (name in RESERVED_SEATS and name != SOLO_SEAT) or not isinstance(config, dict):
            raise ValueError("invalid seat declaration in task.toml")
    return sorted(agents)


def _decode(raw: bytes) -> tuple[str | None, str]:
    if len(raw) > MAX_REPLY_BYTES:
        return None, "exec_error"
    try:
        pair = json.loads(raw)
    except (ValueError, RecursionError):
        return None, "exec_error"
    match pair:
        case [None, "invalid_config"]:
            return None, "invalid_config"
        case [str(host), str(status)] if 0 < len(host) <= 254 and host.isprintable() and status in DNS_STATUSES:
            return host, status
    return None, "exec_error"


def _probe_seat(compose: Path, project: str, seat: str, timeout: int) -> SeatResult:
    assert compose.is_absolute() and SEAT_RE.fullmatch(seat) and 1 <= timeout <= 60
    argv = [
        "docker", "compose", "--project-name", project, "-f", str(compose), "exec", "-T", seat,
        "python3", "-I", "-S", "-c", SEAT_PROBE, str(timeout),
    ]
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        host, status = None, "probe_timeout"
    except OSError:
        host, status = None, "exec_error"
    else:
        if done.returncode == 0:
            host, status = _decode(done.stdout)
        elif done.returncode in (-signal.SIGALRM, 128 + signal.SIGALRM):
            host, status = None, "probe_timeout"
        else:
            host, status = None, "exec_error"
    return {"seat": seat, "hostname": host, "status": status}


def build_report(task_dir: Path, project: str, timeout: int) -> Report:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", project):
        raise ValueError("expected a Docker Compose project name")
    if not 1 <= timeout <= 60:
        raise ValueError("--timeout must be between 1 and 60 seconds")
    seats = _seats(task_dir)
    compose = (task_dir / "environment" / "docker-compose.yaml").resolve(strict=True)
    rows = [_probe_seat(compose, project, seat, timeout) for seat in seats]
    return {"ok": all(row["status"] == "resolved" for row in rows), "seats": rows}


def _text(report: Report) -> str:
    lines = ["seat\thostname\tstatus"]
    lines.extend(f"{row['seat']}\t{row['hostname'] or '-'}\t{row['status']}" for row in report["seats"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.task_dir, args.project, args.timeout)
        text = canon(report) if args.json else _text(report)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        print(text)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


class _Case(NamedTuple):
    url: str | None
    hostname: str | None
    status: str
    fault: str | int = "success"


def _dst_worker(program: str, deadline: str, case: _Case) -> bytes:
    calls: list[str] = []

    def lookup(host: str, port: None, *, type: int) -> list[tuple]:
        calls.append(host)
        assert port is None and type == socket.SOCK_STREAM
        if isinstance(case.fault, int):
            raise socket.gaierror(case.fault, "simulated resolver failure")
        if case.fault == "empty":
            return []
        assert case.fault == "success"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0))]

    stdout = StringIO()
    seat_env = {} if case.url is None else {"RS_URL": case.url}
    with (
        patch.dict(os.environ, seat_env, clear=True),
        patch.object(sys, "argv", ["-c", deadline]),
        patch.object(socket, "getaddrinfo", side_effect=lookup),
        patch.object(signal, "alarm", return_value=0),
        redirect_stdout(stdout),
    ):
        exec(compile(program, "<seat-dns-probe>", "exec"), {"__name__": "__main__"})
    assert calls == ([case.hostname] if case.hostname is not None else [])
    return stdout.getvalue().encode()


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


class _DnsWorld:
    def __init__(self, path: Path, cases: Sequence[_Case], seed: int) -> None:
        assert 1 <= len(cases) <= MAX_SEATS
        names = [f"seat-{i}" for i in range(len(cases))]
        random.Random(seed).shuffle(names)
        self.cases = dict(zip(names, cases, strict=True))
        self.calls: list[str] = []
        self.compose = (path / "environment" / "docker-compose.yaml").resolve()
        self.compose.parent.mkdir(parents=True)
        self.compose.write_text("services:\n" + "".join(f"  {n}: {{image: seat}}\n" for n in names))
        (path / "task.toml").write_text("".join(f"[agents.{n}]\n" for n in names))
        self.args = ["--task-dir", str(path), "--project", "dns-dst", "--timeout", "3"]

    def run(self, argv: list[str], *, timeout: int, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        prefix = ["docker", "compose", "--project-name", "dns-dst", "-f", str(self.compose), "exec", "-T"]
        assert argv[:len(prefix)] == prefix and not kwargs.get("shell")
        seat, *command = argv[len(prefix):]
        assert command[:-2] == ["python3", "-I", "-S", "-c"] and int(command[-1]) == timeout == 3
        assert seat in self.cases and seat not in self.calls
        self.calls.append(seat)
        case = self.cases[seat]
        if case.fault == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        if case.fault == "missing":
            raise FileNotFoundError("docker")
        if case.fault == "signal":
            return subprocess.CompletedProcess(argv, 128 + signal.SIGALRM, b"")
        if case.fault == "nonzero":
            return subprocess.CompletedProcess(argv, 1, b'[\"ignored.invalid\",\"resolved\"]')
        if case.fault == "bad_reply":
            return subprocess.CompletedProcess(argv, 0, b"not a worker reply")
        return subprocess.CompletedProcess(argv, 0, _dst_worker(command[-2], command[-1], case))

    def cli(self, *flags: str) -> str:
        self.calls.clear()
        with patch.object(subprocess, "run", side_effect=self.run):
            code, output, errors = _dst_capture([*self.args, *flags])
        assert self.calls == sorted(self.cases) and not errors
        rows = [
            {"seat": seat, "hostname": case.hostname, "status": case.status}
            for seat, case in sorted(self.cases.items())
        ]
        ok = all(case.status == "resolved" for case in self.cases.values())
        assert code == int("--strict" in flags and not ok)
        if "--json" in flags:
            assert output == canon({"seats": rows, "ok": ok}) + "\n"
        else:
            for row in rows:
                assert f"{row['seat']}\t{row['hostname'] or '-'}\t{row['status']}\n" in output
        return output


def _dst_cases(root: Path) -> None:
    success = _Case("http://user:pass@alpha.invalid:8010/path", "alpha.invalid", "resolved")
    mixed = (
        success,
        _Case("http://missing.invalid", "missing.invalid", "unknown_name", socket.EAI_NONAME),
        _Case("http://retry.invalid", "retry.invalid", "temporary_failure", socket.EAI_AGAIN),
        _Case("http://error.invalid", "error.invalid", "resolver_error", socket.EAI_FAIL),
        _Case("http://empty.invalid", "empty.invalid", "no_address", "empty"),
        _Case(None, None, "invalid_config"),
        _Case(None, None, "exec_error", "nonzero"),
        _Case(None, None, "probe_timeout", "timeout"),
    )
    world = _DnsWorld(root / "mixed task", mixed, 42)
    output = world.cli("--json")
    out = root / "nested" / "report.json"
    assert output == world.cli("--json", "--strict", "--out", str(out)) == out.read_text()
    assert "user:pass" not in world.cli("--strict")
    extra = [
        _Case("relative/path", None, "invalid_config"),
        _Case("http://[broken", None, "invalid_config"),
        _Case("http://main:bad", None, "invalid_config"),
        _Case(None, None, "exec_error", "missing"),
        _Case(None, None, "exec_error", "bad_reply"),
        _Case(None, None, "probe_timeout", "signal"),
    ]
    nodata = getattr(socket, "EAI_NODATA", None)
    if nodata is not None and nodata != socket.EAI_NONAME:
        extra.append(_Case("http://main", "main", "no_address", nodata))
    _DnsWorld(root / "extra", extra, 7).cli("--strict", "--json")
    _DnsWorld(root / "ok", [success, _Case("https://[::1]:443/", "::1", "resolved")], 5).cli("--json", "--strict")
    _DnsWorld(root / "single", [success], 1).cli("--strict")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    denied = AssertionError("unexpected host lookup, network connection or subprocess")
    with (
        TemporaryDirectory(dir=root, prefix="seat-dns-dst-") as raw,
        patch.dict(os.environ, {"RS_URL": "http://host-only.invalid"}),
        patch.object(socket, "socket", side_effect=denied),
        patch.object(socket, "getaddrinfo", side_effect=denied),
        patch.object(subprocess, "Popen", side_effect=denied),
    ):
        scratch = Path(raw)
        _dst_cases(scratch)
        code, output, errors = _dst_capture(["--help"])
        assert code == 0 and not errors and "--task-dir" in output
        args = ["--task-dir", str(scratch / "single"), "--project", "dns-dst"]
        invalid = [[], args[:2], args[2:], [*args, "--timeout", "0"], [*args, "--timeout", "61"]]
        for argv in invalid:
            code, output, errors = _dst_capture(argv)
            assert code == 2 and not output and "error:" in errors
        task = scratch / "single" / "task.toml"
        for text in ("[agents]\n", "[agents.main]\n", "".join(f"[agents.p{i}]\n" for i in range(MAX_SEATS + 1))):
            task.write_text(text)
            code, output, errors = _dst_capture(args)
            assert code == 2 and not output and "error:" in errors


if __name__ == "__main__":
    raise SystemExit(main())
