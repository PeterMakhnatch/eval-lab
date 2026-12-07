from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from http.client import HTTPConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler
from io import StringIO
from pathlib import Path
from random import Random
from socketserver import TCPServer
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
CASES = {"suffix-206": 206, "full-200": 200}
PATH = "/payload.bin"
MIN_PAYLOAD = 2
MAX_PAYLOAD = 16384
DEFAULT_PAYLOAD = 4096
MAX_REQUESTS = 8
DEFAULT_TIMEOUT = 10.0
MAX_TIMEOUT = 60.0
IO_TIMEOUT = 2.0
POLL_INTERVAL = 0.01
EXACT = "exact"
PLACEHOLDERS = ("{url}", "{output}")
DST_SEEDS = tuple(range(6))
_RANGE = re.compile(r"bytes=(\d{1,9})-")
_CONTENT_RANGE = re.compile(r"bytes (\d{1,9})-(\d{1,9})/(\d{1,9})")


class Seen(NamedTuple):
    requested: str | None
    status: int
    sent_bytes: int


class Served(NamedTuple):
    status: int
    content_range: str | None
    body: bytes
    sent: bytes


class Reply(NamedTuple):
    status: int
    content_range: str | None
    body: bytes
    complete: bool


class CaseResult(TypedDict):
    case: str
    expected_status: int
    partial_bytes: int | None
    restart_range: str | None
    restart_status: int | None
    request_count: int
    client_success: bool
    output_bytes: int | None
    output_sha256: str | None
    outcome: str
    ok: bool


@dataclass
class Plan:
    payload: bytes
    ranged: bool
    cut: int
    skew: int = 0
    requests: list[Seen] = field(default_factory=list)

    def reply(self, path: str, requested: str | None) -> Served:
        total = len(self.payload)
        assert 0 < self.cut < total <= MAX_PAYLOAD and self.skew >= 0
        assert len(self.requests) <= MAX_REQUESTS
        if len(self.requests) == MAX_REQUESTS:
            return Served(503, None, b"", b"")
        match = _RANGE.fullmatch(requested or "") if self.ranged else None
        start = int(match[1]) if match else 0
        if path != PATH:
            served = Served(404, None, b"", b"")
        elif start >= total:
            served = Served(416, f"bytes */{total}", b"", b"")
        elif match:
            begin = max(0, start - self.skew)
            body = self.payload[begin:]
            served = Served(206, f"bytes {begin}-{total - 1}/{total}", body, body)
        else:
            served = Served(200, None, self.payload, self.payload)
        if not self.requests:
            served = served._replace(sent=served.body[: self.cut])
        self.requests.append(Seen(requested, served.status, len(served.sent)))
        return served


class _Server(TCPServer):
    def __init__(self, plan: Plan) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.plan = plan
        self.timeout = POLL_INTERVAL

    @property
    def url(self) -> str:
        port = self.server_address[1]
        assert type(port) is int and 0 < port < 65536
        return f"http://127.0.0.1:{port}{PATH}"


class _Handler(BaseHTTPRequestHandler):
    timeout = IO_TIMEOUT

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        assert isinstance(self.server, _Server)
        plan = self.server.plan
        served = plan.reply(self.path, self.headers.get("Range"))
        self.send_response_only(served.status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(served.body)))
        self.send_header("Accept-Ranges", "bytes" if plan.ranged else "none")
        if served.content_range is not None:
            self.send_header("Content-Range", served.content_range)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(served.sent)


Send = Callable[[Mapping[str, str]], Reply]
Fetch = Callable[[Send, Path], bool]
Client = Callable[[_Server, Path], bool]


def _exchange(server: _Server, headers: Mapping[str, str]) -> Reply:
    port = server.server_address[1]
    assert type(port) is int
    with closing(HTTPConnection("127.0.0.1", port, timeout=IO_TIMEOUT)) as connection:
        connection.request("GET", PATH, headers=dict(headers))
        server.handle_request()
        response = connection.getresponse()
        declared = response.getheader("Content-Length", "")
        assert declared.isascii() and declared.isdecimal() and int(declared) <= MAX_PAYLOAD
        try:
            body, complete = response.read(), True
        except IncompleteRead as exc:
            body, complete = exc.partial, False
        return Reply(response.status, response.getheader("Content-Range"), body, complete)


def reference_fetch(send: Send, output: Path) -> bool:
    have = output.stat().st_size if output.is_file() else 0
    reply = send({"Range": f"bytes={have}-"} if have else {})
    if reply.status == 200:
        output.write_bytes(reply.body)
        return reply.complete
    match = _CONTENT_RANGE.fullmatch(reply.content_range or "")
    if reply.status != 206 or match is None:
        return False
    first, last, total = (int(group) for group in match.groups())
    if first != have or last + 1 != total or len(reply.body) > total - first:
        return False
    with output.open("ab") as stream:
        stream.write(reply.body)
    return reply.complete


def in_process(fetch: Fetch) -> Client:
    return lambda server, output: fetch(lambda headers: _exchange(server, headers), output)


def _run_command(server: _Server, argv: Sequence[str], cwd: Path, timeout: float) -> bool:
    assert argv and 0 < timeout <= MAX_TIMEOUT
    env = {key: value for key, value in os.environ.items() if not key.lower().endswith("_proxy")}
    with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as runner:
        try:
            deadline = time.monotonic() + timeout
            for _ in range(int(timeout / POLL_INTERVAL) + 4):
                if runner.poll() is not None:
                    return runner.returncode == 0
                if time.monotonic() >= deadline:
                    break
                server.handle_request()
            return False
        finally:
            if runner.poll() is None:
                runner.kill()


def command_client(template: Sequence[str], timeout: float) -> Client:
    assert all(any(mark in part for part in template) for mark in PLACEHOLDERS)

    def run(server: _Server, output: Path) -> bool:
        argv = [part.replace("{url}", server.url).replace("{output}", str(output)) for part in template]
        return _run_command(server, argv, output.parent, timeout)

    return run


def _read(path: Path) -> bytes | None:
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        return stream.read(2 * MAX_PAYLOAD + 1)


def _outcome(
    payload: bytes, partial: bytes | None, output: bytes | None, success: bool, restart: Seen | None, expected: int
) -> str:
    if partial is None or not 0 < len(partial) < len(payload) or not payload.startswith(partial):
        return "no_partial"
    if restart is None:
        return "no_restart_request"
    if restart.status != expected:
        return "unexpected_restart_status"
    if output is None:
        return "missing_output"
    if not success:
        return "refused" if output == partial else "failed"
    if output == payload:
        return EXACT
    if output == partial + payload:
        return "duplicated_prefix"
    return "truncated" if payload.startswith(output) else "mismatch"


def probe_case(name: str, client: Client, payload: bytes, cut: int, root: Path, skew: int = 0) -> CaseResult:
    assert name in CASES and 0 < cut < len(payload) <= MAX_PAYLOAD
    root.mkdir(parents=True, exist_ok=True)
    output = root / f"{name}.bin"
    assert not output.exists()
    plan = Plan(payload, CASES[name] == 206, cut, skew)
    with _Server(plan) as server:
        client(server, output)
        partial = _read(output)
        seen = len(plan.requests)
        success = client(server, output)
    final = _read(output)
    restart = plan.requests[seen] if len(plan.requests) > seen else None
    outcome = _outcome(payload, partial, final, success, restart, CASES[name])
    return {
        "case": name,
        "expected_status": CASES[name],
        "partial_bytes": None if partial is None else len(partial),
        "restart_range": None if restart is None else restart.requested,
        "restart_status": None if restart is None else restart.status,
        "request_count": len(plan.requests),
        "client_success": success,
        "output_bytes": None if final is None else len(final),
        "output_sha256": None if final is None else hashlib.sha256(final).hexdigest(),
        "outcome": outcome,
        "ok": outcome == EXACT,
    }


def build_report(
    names: Sequence[str], client: Client, label: str, payload: bytes, cut: int, root: Path
) -> dict[str, Any]:
    assert 0 < len(names) <= len(CASES) and len(set(names)) == len(names)
    rows = [probe_case(name, client, payload, cut, root) for name in names]
    return {
        "schema": SCHEMA,
        "client": label,
        "payload_bytes": len(payload),
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "cut_bytes": cut,
        "ok": all(row["ok"] for row in rows),
        "cases": rows,
    }


def _shown(value: object) -> str:
    return "none" if value is None else str(value)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"HTTP range restart probe: client={report['client']} "
        f"payload_bytes={report['payload_bytes']} cut_bytes={report['cut_bytes']}"
    ]
    for row in report["cases"]:
        lines.append(
            f"{row['case']}: partial_bytes={_shown(row['partial_bytes'])} "
            f"restart_range={_shown(row['restart_range'])} restart_status={_shown(row['restart_status'])} "
            f"output_bytes={_shown(row['output_bytes'])} "
            f"client={'success' if row['client_success'] else 'failure'} outcome={row['outcome']}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.http_range_restart",
        description="Interrupt a download from a loopback server, restart it, and require the exact file bytes "
        "when the restart gets a 206 suffix or a 200 full body.",
        allow_abbrev=False,
    )
    parser.add_argument("--case", choices=("all", *CASES), default="all", help="select the restart response")
    parser.add_argument("--command", help="fetch command to probe, with {url} and {output} placeholders "
                        "(default: the built-in reference fetch)")
    parser.add_argument("--size", type=int, default=DEFAULT_PAYLOAD, help="payload size in bytes")
    parser.add_argument("--cut", type=int, help="bytes delivered before the first transfer drops (default: half)")
    parser.add_argument("--seed", type=int, default=0, help="seed for the payload bytes")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="seconds allowed per command run")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every restart yields the exact bytes")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _client(command: str | None, timeout: float) -> tuple[str, Client]:
    if not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"--timeout must be above 0 and at most {MAX_TIMEOUT:g} seconds")
    if command is None:
        return "reference", in_process(reference_fetch)
    template = shlex.split(command)
    if not all(any(mark in part for part in template) for mark in PLACEHOLDERS):
        raise ValueError("--command must contain the {url} and {output} placeholders")
    return Path(template[0]).name, command_client(template, timeout)


def _run(args: argparse.Namespace) -> dict[str, Any]:
    if not MIN_PAYLOAD <= args.size <= MAX_PAYLOAD:
        raise ValueError(f"--size must be from {MIN_PAYLOAD} to {MAX_PAYLOAD} bytes")
    cut = args.size // 2 if args.cut is None else args.cut
    if not 0 < cut < args.size:
        raise ValueError("--cut must be above 0 and below --size")
    label, client = _client(args.command, args.timeout)
    names = tuple(CASES) if args.case == "all" else (args.case,)
    payload = Random(args.seed).randbytes(args.size)
    with tempfile.TemporaryDirectory(prefix="http-range-restart-") as directory:
        return build_report(names, client, label, payload, cut, Path(directory))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = _run(args)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is None:
            sys.stdout.write(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture(*argv: str) -> tuple[int, str, str]:
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _ranged(output: Path) -> dict[str, str]:
    have = output.stat().st_size if output.is_file() else 0
    return {"Range": f"bytes={have}-"} if have else {}


def _dst_blind_append(send: Send, output: Path) -> bool:
    reply = send(_ranged(output))
    with output.open("ab") as stream:
        stream.write(reply.body)
    return reply.complete


def _dst_rewrite_suffix(send: Send, output: Path) -> bool:
    reply = send(_ranged(output))
    output.write_bytes(reply.body)
    return reply.complete


def _dst_refuse_full(send: Send, output: Path) -> bool:
    headers = _ranged(output)
    reply = send(headers)
    if headers and reply.status != 206:
        return False
    return _dst_blind_append(lambda _: reply, output)


def _dst_discard_partial(send: Send, output: Path) -> bool:
    reply = send({})
    if reply.complete:
        output.write_bytes(reply.body)
    return reply.complete


def _dst_unranged(send: Send, output: Path) -> bool:
    reply = send({})
    output.write_bytes(reply.body)
    return reply.complete


def _dst_idle(send: Send, output: Path) -> bool:
    return output.is_file() or _dst_unranged(send, output)


_DST_FAULTS: tuple[tuple[Fetch, str, str], ...] = (
    (reference_fetch, EXACT, EXACT),
    (_dst_blind_append, EXACT, "duplicated_prefix"),
    (_dst_rewrite_suffix, "mismatch", EXACT),
    (_dst_refuse_full, EXACT, "refused"),
    (_dst_discard_partial, "no_partial", "no_partial"),
    (_dst_unranged, "unexpected_restart_status", EXACT),
    (_dst_idle, "no_restart_request", "no_restart_request"),
)
_DST_CHILD = """
import os, socket, sys
url, output = sys.argv[1:]
host, port = url.split("/")[2].split(":")
have = os.path.getsize(output) if os.path.exists(output) else 0
ranged = "Range: bytes=%d-\\r\\n" % have if have else ""
with socket.create_connection((host, int(port)), 2) as stream:
    stream.sendall(("GET /" + url.split("/", 3)[3] + " HTTP/1.0\\r\\n" + ranged + "\\r\\n").encode())
    data = b"".join(iter(lambda: stream.recv(65536), b""))
head, _, body = data.partition(b"\\r\\n\\r\\n")
with open(output, "ab") as target:
    target.write(body)
lengths = [int(line[15:]) for line in head.split(b"\\r\\n") if line.lower().startswith(b"content-length:")]
sys.exit(0 if lengths == [len(body)] else 18)
"""


def _dst_faults(root: Path) -> None:
    for seed in DST_SEEDS:
        rng = Random(seed)
        size = rng.randrange(MIN_PAYLOAD, 513)
        payload = b"\x00" + bytes(rng.randrange(1, 256) for _ in range(size - 1))
        cut = rng.randrange(1, size)
        for index, (fetch, ranged, full) in enumerate(_DST_FAULTS):
            scratch = root / f"seed-{seed}-{index}"
            report = build_report(tuple(CASES), in_process(fetch), "dst", payload, cut, scratch)
            rows = report["cases"]
            assert [row["outcome"] for row in rows] == [ranged, full], (seed, index, rows)
            assert report["ok"] == (ranged == full == EXACT)
            assert report["payload_bytes"] == size and report["cut_bytes"] == cut
            for row in rows:
                assert row["partial_bytes"] in (None, cut) and row["request_count"] <= 2
                assert row["restart_status"] in (None, 200, 206)
                if row["restart_status"] == 206:
                    assert row["case"] == "suffix-206" and row["restart_range"] == f"bytes={cut}-"
                if row["ok"]:
                    assert row["client_success"] and row["restart_status"] == row["expected_status"]
                    assert row["output_sha256"] == report["payload_sha256"] and row["output_bytes"] == size


def _dst_server(root: Path) -> None:
    payload, cut = bytes(range(1, 65)), 32
    for skew in (1, 7, 40):
        row = probe_case("suffix-206", in_process(reference_fetch), payload, cut, root / f"skew-{skew}", skew)
        assert row["outcome"] == "refused" and row["restart_status"] == 206 and row["output_bytes"] == cut
        row = probe_case("suffix-206", in_process(_dst_blind_append), payload, cut, root / f"blind-{skew}", skew)
        assert row["outcome"] == ("duplicated_prefix" if skew >= cut else "mismatch") and not row["ok"]
    plan = Plan(b"abcdef", True, 3)
    assert plan.reply(PATH, None) == Served(200, None, b"abcdef", b"abc")
    assert plan.reply(PATH, "bytes=3-") == Served(206, "bytes 3-5/6", b"def", b"def")
    assert plan.reply(PATH, "bytes=6-") == Served(416, "bytes */6", b"", b"")
    assert plan.reply("/other", "bytes=3-").status == 404
    assert plan.reply(PATH, "bytes=1-2") == Served(200, None, b"abcdef", b"abcdef")
    assert Plan(b"abcdef", False, 3).reply(PATH, "bytes=3-") == Served(200, None, b"abcdef", b"abc")
    for _ in range(MAX_REQUESTS):
        plan.reply(PATH, None)
    assert len(plan.requests) == MAX_REQUESTS and plan.reply(PATH, None).status == 503
    seen = Seen("bytes=3-", 206, 3)
    assert _outcome(b"abcdef", b"abc", None, True, seen, 206) == "missing_output"
    assert _outcome(b"abcdef", b"abc", b"abcd", False, seen, 206) == "failed"
    assert _outcome(b"abcdef", b"abc", b"abcdef", False, seen, 206) == "failed"
    assert _outcome(b"abcdef", b"abc", b"abc", True, seen, 206) == "truncated"
    assert _outcome(b"abcdef", b"abc", b"abcdef", True, seen, 200) == "unexpected_restart_status"
    for partial in (None, b"", b"abd", b"abcdef"):
        assert _outcome(b"abcdef", partial, b"abcdef", True, seen, 206) == "no_partial"


def _dst_flags(root: Path) -> None:
    code, text, errors = _capture("--help")
    assert code == 0 and not errors and all(flag in text for flag in ("--command", "--cut", "--strict", "--out"))
    args = build_parser().parse_args(())
    assert (args.case, args.command, args.size, args.cut, args.seed) == ("all", None, DEFAULT_PAYLOAD, None, 0)
    assert args.timeout == DEFAULT_TIMEOUT and args.out is None and not args.json and not args.strict
    code, text, errors = _capture("--json", "--strict")
    report = json.loads(text)
    assert code == 0 and not errors and text == canon(report) + "\n" and report["ok"]
    assert report["client"] == "reference" and report["cut_bytes"] == DEFAULT_PAYLOAD // 2
    assert [(row["case"], row["restart_status"], row["outcome"]) for row in report["cases"]] == [
        ("suffix-206", 206, EXACT), ("full-200", 200, EXACT)
    ]
    assert _capture("--json", "--seed", "0") == (0, text, "")
    assert json.loads(_capture("--json", "--seed", "1")[1])["payload_sha256"] != report["payload_sha256"]
    code, text, errors = _capture("--case", "full-200", "--size", "9", "--cut", "8", "--strict")
    assert code == 0 and not errors and "client=reference payload_bytes=9 cut_bytes=8" in text
    assert "full-200: partial_bytes=8 restart_range=bytes=8- restart_status=200 output_bytes=9" in text
    assert "suffix-206" not in text
    bad = (
        ("--case", "missing"), ("--size", "1"), ("--size", str(MAX_PAYLOAD + 1)), ("--cut", "0"),
        ("--size", "8", "--cut", "8"), ("--timeout", "0"), ("--timeout", "nan"), ("--command", "fetch {url}"),
        ("--command", "'"), ("--command", shlex.quote(str(root / "absent-fetcher")) + " {url} {output}"),
    )
    for argv in bad:
        code, text, errors = _capture(*argv, "--out", str(root / "bad.txt"))
        assert code == 2 and not text and "error:" in errors, argv
    assert not (root / "bad.txt").exists()


def _dst_command(root: Path) -> None:
    command = shlex.join((sys.executable, "-I", "-S", "-c", _DST_CHILD, "{url}", "{output}"))
    path = root / "nested" / "command.json"
    argv = ("--command", command, "--size", "64", "--cut", "5", "--json", "--out", str(path))
    code, text, errors = _capture(*argv, "--strict")
    assert code == 1 and not text and not errors
    report = json.loads(path.read_text(encoding="utf-8"))
    assert path.read_text(encoding="utf-8") == canon(report) + "\n"
    assert report["client"] == Path(sys.executable).name and not report["ok"]
    ranged, full = report["cases"]
    assert (ranged["outcome"], ranged["restart_range"], ranged["output_bytes"]) == (EXACT, "bytes=5-", 64)
    assert (full["outcome"], full["restart_status"], full["output_bytes"]) == ("duplicated_prefix", 200, 69)
    assert ranged["output_sha256"] == report["payload_sha256"] != full["output_sha256"]
    assert _capture(*argv, "--case", "suffix-206", "--strict") == (0, "", "")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        scratch = Path(directory)
        _dst_faults(scratch / "faults")
        _dst_server(scratch / "server")
        _dst_flags(scratch)
        _dst_command(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
