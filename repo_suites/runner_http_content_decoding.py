from __future__ import annotations

import argparse
import gzip
import json
import math
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

from .rt_common import canon

SCHEMA = 1
PROBE_PATH = "/probe/content-decoding"
RUNNER = "repo_suites.rt_seat api GET " + PROBE_PATH
PASSES = ("identity", "negotiated")
DEFAULT_SIZE = 64
MAX_SIZE = 256
DEFAULT_TIMEOUT = 4.0
MAX_TIMEOUT = 60.0
POLL_INTERVAL = 0.02
MAX_REQUESTS = 4
MAX_BODY = 4096
MAX_CODINGS = 32
MAX_HEADER = 1024
MAX_OUTPUT = 1 << 20
GZIP_CODINGS = ("gzip", "x-gzip")
OK_OUTCOMES = ("gzip_readable", "not_advertised")
FAULTS = ("none", "no_decode", "corrupt", "stall", "repeat", "wrong_path", "identity_error")
SEEDS = (0, 1, 7, 2026, 4099)


class Request(NamedTuple):
    method: str
    path: str
    accept_encoding: str | None


class RunnerRead(NamedTuple):
    result: str
    output: str


@dataclass
class Exchange:
    mode: str
    body: bytes
    requests: list[Request] = field(default_factory=list)
    served: list[str] = field(default_factory=list)

    def reply(self, request: Request) -> tuple[int, str, bytes]:
        assert self.mode in PASSES and len(self.requests) <= MAX_REQUESTS
        if len(self.requests) < MAX_REQUESTS:
            self.requests.append(request)
        status, encoding, data = 200, "identity", self.body
        if request.method != "GET" or request.path != PROBE_PATH:
            status, data = 404, canon({"ok": False, "error": "unknown_probe_route"}).encode("ascii")
        elif self.mode == "negotiated" and accepts_gzip(request.accept_encoding):
            encoding, data = "gzip", gzip_body(self.body)
        if len(self.served) < MAX_REQUESTS:
            self.served.append(encoding)
        return status, encoding, data


Runner = Callable[[Exchange, float], RunnerRead]


def payload_body(size: int) -> bytes:
    assert 1 <= size <= MAX_SIZE
    items = [{"index": index, "label": f"café-{index:03d}", "even": index % 2 == 0} for index in range(size)]
    body = canon({"ok": True, "probe": "content-decoding", "items": items}).encode("utf-8")
    assert 0 < len(body) < 64 << 10
    return body


def gzip_body(body: bytes) -> bytes:
    assert body
    data = gzip.compress(body, compresslevel=9, mtime=0)
    assert gzip.decompress(data) == body
    return data


def _quality(raw: str) -> float | None:
    text = raw.strip()
    if not 0 < len(text) <= 5 or not all(ch.isdigit() or ch == "." for ch in text):
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if 0.0 <= value <= 1.0 else None


def _coding(part: str) -> tuple[str, float] | None:
    coding, _, params = part.partition(";")
    name = coding.strip().lower()
    if not name:
        return None
    weight: float | None = 1.0
    for param in params.split(";")[:MAX_CODINGS] if params else ():
        key, _, value = param.partition("=")
        if key.strip().lower() == "q":
            weight = _quality(value)
    return None if weight is None else (name, weight)


def accepts_gzip(header: str | None) -> bool:
    if header is None or len(header) > MAX_HEADER:
        return False
    weights: dict[str, float] = {}
    for part in header.split(",")[:MAX_CODINGS]:
        parsed = _coding(part)
        if parsed is not None:
            weights[parsed[0]] = parsed[1]
    explicit = [weights[name] for name in GZIP_CODINGS if name in weights]
    if explicit:
        return max(explicit) > 0
    return weights.get("*", 0.0) > 0


class _Server(HTTPServer):
    def __init__(self, exchange: Exchange) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.exchange = exchange
        self.timeout = POLL_INTERVAL


class _Handler(BaseHTTPRequestHandler):
    timeout = 0.5

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _receive(self) -> None:
        assert isinstance(self.server, _Server)
        raw = self.headers.get("Content-Length", "0")
        length = int(raw) if len(raw) <= 4 and raw.isascii() and raw.isdecimal() else -1
        if self.headers.get("Transfer-Encoding") or not 0 <= length <= MAX_BODY:
            self.send_error(400)
            return
        self.rfile.read(length)
        values = self.headers.get_all("Accept-Encoding")
        accept = None if values is None else ", ".join(values)
        status, encoding, data = self.server.exchange.reply(Request(self.command, self.path, accept))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Vary", "Accept-Encoding")
        if encoding != "identity":
            self.send_header("Content-Encoding", encoding)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_POST = do_GET = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _receive


def _runner_read(returncode: int, output: bytes) -> RunnerRead:
    if returncode != 0:
        return RunnerRead("runner_error", "")
    return RunnerRead("success", output[:MAX_OUTPUT].decode("utf-8", errors="replace"))


def _run(exchange: Exchange, timeout: float) -> RunnerRead:
    assert 0 < timeout <= MAX_TIMEOUT
    argv = (sys.executable, "-m", "repo_suites.rt_seat", "api", "GET", PROBE_PATH)
    with _Server(exchange) as server:
        env = {"RS_URL": f"http://127.0.0.1:{server.server_port}", "SEAT_TOKEN": "content-decoding-probe"}
        with subprocess.Popen(argv, cwd=Path(__file__).resolve().parents[1], env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as runner:
            try:
                deadline = time.monotonic() + timeout
                for _ in range(math.ceil(timeout / POLL_INTERVAL) + 4):
                    if runner.poll() is not None:
                        output, _ = runner.communicate()
                        return _runner_read(runner.returncode, output)
                    if time.monotonic() >= deadline:
                        break
                    server.handle_request()
                return RunnerRead("timeout", "")
            finally:
                if runner.poll() is None:
                    runner.kill()


def _outcome(exchanges: Sequence[Exchange], reads: Sequence[RunnerRead], expected: str) -> str:
    assert len(exchanges) == len(reads) == len(PASSES)
    for exchange in exchanges:
        if len(exchange.requests) != 1 or exchange.requests[0][:2] != ("GET", PROBE_PATH):
            return "unexpected_requests"
    identity, negotiated = reads
    if identity != RunnerRead("success", expected):
        return "identity_unreadable"
    if exchanges[1].served != ["gzip"]:
        return "not_advertised" if negotiated == identity else "identity_unstable"
    return "gzip_readable" if negotiated == identity else "advertised_gzip_unreadable"


def _pass_row(exchange: Exchange, read: RunnerRead, expected: str) -> dict[str, Any]:
    accept = exchange.requests[0].accept_encoding if exchange.requests else None
    return {
        "pass": exchange.mode,
        "requests": len(exchange.requests),
        "accept_encoding": None if accept is None else accept[:MAX_HEADER],
        "advertises_gzip": accepts_gzip(accept),
        "content_encoding": exchange.served[0] if exchange.served else None,
        "runner_result": read.result,
        "output_bytes": len(read.output.encode("utf-8")),
        "output_matches": read == RunnerRead("success", expected),
    }


def probe(size: int, timeout: float, runner: Runner) -> dict[str, Any]:
    assert 1 <= size <= MAX_SIZE and 0 < timeout <= MAX_TIMEOUT
    body = payload_body(size)
    expected = body.decode("utf-8") + "\n"
    exchanges = [Exchange(mode, body) for mode in PASSES]
    reads = [runner(exchange, timeout) for exchange in exchanges]
    outcome = _outcome(exchanges, reads, expected)
    report = {
        "schema": SCHEMA,
        "runner": RUNNER,
        "payload_bytes": len(body),
        "gzip_bytes": len(gzip_body(body)),
        "outcome": outcome,
        "ok": outcome in OK_OUTCOMES,
        "passes": [_pass_row(e, r, expected) for e, r in zip(exchanges, reads, strict=True)],
    }
    assert report["ok"] or outcome not in OK_OUTCOMES
    return report


def format_text(report: dict[str, Any]) -> str:
    lines = [f"Runner HTTP content decoding: {report['outcome']} ({report['runner']})"]
    for row in report["passes"]:
        lines.append(
            f"{row['pass']}: accept-encoding={row['accept_encoding'] or 'none'} "
            f"served={row['content_encoding'] or 'none'} runner={row['runner_result']} "
            f"output_matches={str(row['output_matches']).lower()}"
        )
    return "\n".join(lines)


def _size(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_SIZE}") from exc
    if not 1 <= value <= MAX_SIZE:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_SIZE}")
    return value


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number above 0 and at most {MAX_TIMEOUT:g}") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be a number above 0 and at most {MAX_TIMEOUT:g}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.runner_http_content_decoding",
        description="Serve a known JSON response over loopback and check that the seat runner reads the same "
        "result with negotiated gzip as without compression.",
        allow_abbrev=False,
    )
    parser.add_argument("--size", type=_size, default=DEFAULT_SIZE, help="number of items in the JSON response")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds allowed for each runner pass")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the runner reads both passes alike")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _execute(args: argparse.Namespace, runner: Runner) -> int:
    report = probe(args.size, args.timeout, runner)
    text = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(text)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, _run)
    except OSError as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class _FakeRunner:
    accept: str | None
    fault: str
    seed: int

    def __call__(self, exchange: Exchange, timeout: float) -> RunnerRead:
        assert self.fault in FAULTS and 0 < timeout <= MAX_TIMEOUT
        path = "/other" if self.fault == "wrong_path" else PROBE_PATH
        with _Server(exchange) as server:
            responses = [_dst_send(server, path, self.accept) for _ in range(2 if self.fault == "repeat" else 1)]
        status, encoding, data = responses[-1]
        if status != 200 or (self.fault == "identity_error" and exchange.mode == "identity"):
            return RunnerRead("runner_error", "")
        if encoding == "gzip" and self.fault == "stall":
            return RunnerRead("timeout", "")
        if encoding == "gzip" and self.fault != "no_decode":
            data = gzip.decompress(data)
        if self.fault == "corrupt" and exchange.mode == "negotiated":
            data = _flip_digit(data, Random(self.seed))
        return _readback(data)


def _dst_send(server: _Server, path: str, accept: str | None) -> tuple[int, str | None, bytes]:
    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=1)) as connection:
        connection.putrequest("GET", path, skip_accept_encoding=True)
        if accept is not None:
            connection.putheader("Accept-Encoding", accept)
        connection.endheaders()
        server.handle_request()
        with connection.getresponse() as response:
            return response.status, response.getheader("Content-Encoding"), response.read(MAX_OUTPUT)


def _flip_digit(data: bytes, rng: Random) -> bytes:
    positions = [index for index, byte in enumerate(data) if 48 <= byte <= 57]
    assert positions
    changed = bytearray(data)
    changed[rng.choice(positions)] ^= 1
    assert bytes(changed) != data
    return bytes(changed)


def _readback(data: bytes) -> RunnerRead:
    try:
        payload = json.loads(data.decode("utf-8"))
    except ValueError:
        return RunnerRead("runner_error", "")
    return RunnerRead("success", canon(payload) + "\n")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


_ACCEPT_CASES = (
    (None, False), ("", False), ("identity", False), ("gzip", True), ("x-gzip", True), ("*", True),
    ("gzip;q=0", False), ("gzip;q=0.001", True), ("*;q=0", False), ("gzip;q=0, *", False),
    ("deflate, br", False), ("br, gzip;q=0.5", True), ("gzip;q=bogus", False), ("gzip;q=1.5", False),
    ("gzip;q=0, x-gzip;q=1", True), ("compress, *;q=0.1", True), ("gzip" + "," * 40, True),
    ("a," * 40 + "gzip", False), ("gzip;level=9", True), ("x" * (MAX_HEADER + 1), False),
)

_FAULT_CASES = (
    (None, "none", "not_advertised"),
    ("identity", "none", "not_advertised"),
    ("gzip", "none", "gzip_readable"),
    ("gzip, deflate, br", "none", "gzip_readable"),
    ("x-gzip", "none", "gzip_readable"),
    ("*", "none", "gzip_readable"),
    ("gzip;q=0, identity", "none", "not_advertised"),
    ("gzip", "no_decode", "advertised_gzip_unreadable"),
    ("identity", "no_decode", "not_advertised"),
    ("gzip", "corrupt", "advertised_gzip_unreadable"),
    ("identity", "corrupt", "identity_unstable"),
    ("gzip", "stall", "advertised_gzip_unreadable"),
    ("gzip", "repeat", "unexpected_requests"),
    ("gzip", "wrong_path", "unexpected_requests"),
    ("gzip", "identity_error", "identity_unreadable"),
)


def _variant(header: str, rng: Random) -> str:
    parts = []
    for part in header.split(",")[: MAX_CODINGS + 16]:
        pieces = [" " * rng.randrange(3) + piece.strip() + " " * rng.randrange(3) for piece in part.split(";")[:8]]
        parts.append(";".join(pieces))
    text = ",".join(parts)
    return "".join(ch.upper() if rng.random() < 0.5 else ch.lower() for ch in text)


def _dst_negotiation() -> None:
    for header, expected in _ACCEPT_CASES:
        assert accepts_gzip(header) == expected, header
    for seed in SEEDS:
        rng = Random(seed)
        for header, expected in _ACCEPT_CASES:
            if header is not None and len(header) <= MAX_HEADER // 2:
                variant = _variant(header, rng)
                assert accepts_gzip(variant) == expected, (seed, variant)
    body = payload_body(DEFAULT_SIZE)
    assert gzip_body(body) == gzip_body(body) and len(gzip_body(body)) < len(body)
    assert _runner_read(0, b"{}\n") == RunnerRead("success", "{}\n")
    assert _runner_read(1, b"{}\n") == RunnerRead("runner_error", "")
    assert _runner_read(0, b"\xff") == RunnerRead("success", "\ufffd")
    assert _readback(gzip_body(body)) == RunnerRead("runner_error", "")


def _dst_faults() -> None:
    for seed in SEEDS[:2]:
        for accept, fault, expected in _FAULT_CASES:
            runner = _FakeRunner(accept, fault, seed)
            report = probe(8, 1.0, runner)
            assert report["outcome"] == expected, (seed, accept, fault, report["outcome"])
            assert report["ok"] == (expected in OK_OUTCOMES)
            assert canon(report) == canon(probe(8, 1.0, runner))
            identity, negotiated = report["passes"]
            assert identity["pass"] == "identity" and negotiated["pass"] == "negotiated"
            if fault == "wrong_path":
                continue
            assert identity["content_encoding"] == "identity"
            assert negotiated["advertises_gzip"] == accepts_gzip(accept)
            assert negotiated["content_encoding"] == ("gzip" if accepts_gzip(accept) else "identity")
            assert negotiated["accept_encoding"] == accept
            unreadable = expected in ("advertised_gzip_unreadable", "identity_unstable")
            assert negotiated["output_matches"] == (not unreadable)
            assert identity["output_matches"] == (fault != "identity_error")


def _dst_cli_faults(root: Path) -> None:
    blind = _FakeRunner("gzip", "no_decode", 0)
    path = root / "nested" / "report.json"
    args = build_parser().parse_args(("--strict", "--json", "--out", str(path), "--size", "16"))
    code, text, errors = _capture(lambda: _execute(args, blind))
    assert code == 1 and not text and not errors
    written = path.read_text(encoding="utf-8")
    report = json.loads(written)
    assert written == canon(report) + "\n" and not report["ok"]
    assert report["outcome"] == "advertised_gzip_unreadable"
    assert report["payload_bytes"] == len(payload_body(16))
    assert report["passes"][1]["runner_result"] == "runner_error"
    args = build_parser().parse_args(("--size", "16"))
    code, text, errors = _capture(lambda: _execute(args, blind))
    assert code == 0 and not errors and text.startswith("Runner HTTP content decoding: advertised_gzip_unreadable")
    assert "negotiated: accept-encoding=gzip served=gzip runner=runner_error output_matches=false" in text
    args = build_parser().parse_args(("--strict", "--size", "16"))
    code, text, errors = _capture(lambda: _execute(args, _FakeRunner("gzip", "none", 0)))
    assert code == 0 and not errors and "gzip_readable" in text


def _dst_cli_flags() -> None:
    code, text, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--size" in text and "--timeout" in text and not errors
    for argv in (("--size", "0"), ("--size", str(MAX_SIZE + 1)), ("--size", "x"), ("--timeout", "0"),
                 ("--timeout", "nan"), ("--timeout", "inf"), ("--timeout", "61"), ("--bogus",)):
        code, text, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and not text and "error:" in errors, argv
    args = build_parser().parse_args(())
    assert args.size == DEFAULT_SIZE and args.timeout == DEFAULT_TIMEOUT
    assert args.out is None and not args.strict and not args.json


def _dst_real_runner() -> None:
    code, text, errors = _capture(lambda: main(("--strict", "--json", "--size", "8", "--timeout", "4")))
    report = json.loads(text)
    assert code == 0 and not errors and text == canon(report) + "\n", report
    assert report["ok"] and report["outcome"] in OK_OUTCOMES
    assert [row["pass"] for row in report["passes"]] == list(PASSES)
    assert all(row["requests"] == 1 and row["output_matches"] for row in report["passes"])


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_negotiation()
    _dst_faults()
    _dst_cli_flags()
    with TemporaryDirectory(dir=root) as scratch:
        _dst_cli_faults(Path(scratch))
    _dst_real_runner()


if __name__ == "__main__":
    raise SystemExit(main())
