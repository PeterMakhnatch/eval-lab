from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple
from unittest.mock import patch

from .rt_common import canon

CODES = (307, 308)
SOURCE = "/redirect"
TARGET = "/receipt"
BODY = canon({"message": "replay café", "sequence": 17}).encode("utf-8")
MAX_BODY = 4096
TIMEOUT = 4
POLL_INTERVAL = 0.02


class Request(NamedTuple):
    path: str
    method: str
    body: bytes


@dataclass
class Exchange:
    code: int
    requests: list[Request] = field(default_factory=list)

    def reply(self, request: Request) -> tuple[int, bytes]:
        assert self.code in CODES and len(self.requests) <= 3
        if len(self.requests) < 3:
            self.requests.append(request)
        if request.path == SOURCE:
            return self.code, _redirect_reply(self.code)
        if request.path == TARGET:
            return 200, b'{"ok":true}'
        return 404, b'{"ok":false}'


def _redirect_reply(code: int) -> bytes:
    return canon({"ok": False, "redirect_status": code}).encode("ascii")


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
        body = self.rfile.read(length)
        if len(body) != length:
            self.send_error(400)
            return
        code, data = self.server.exchange.reply(Request(self.path, self.command, body))
        self.send_response(code)
        if code in CODES:
            self.send_header("Location", TARGET)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_POST = do_GET = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _receive


def _runner_result(returncode: int, stderr: bytes, code: int) -> str:
    if returncode == 0:
        return "success"
    if returncode == 1 and stderr.strip() == _redirect_reply(code):
        return "redirect_refusal"
    return "runner_error"


def _run(exchange: Exchange) -> str:
    argv = (sys.executable, "-m", "repo_suites.rt_seat", "api", "POST", SOURCE, BODY.decode("utf-8"))
    with _Server(exchange) as server:
        env = {"RS_URL": f"http://127.0.0.1:{server.server_port}", "SEAT_TOKEN": "redirect-probe"}
        with subprocess.Popen(argv, cwd=Path(__file__).resolve().parents[1], env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as runner:
            try:
                deadline = time.monotonic() + TIMEOUT
                for _ in range(int(TIMEOUT / POLL_INTERVAL) + 4):
                    if runner.poll() is not None:
                        _, stderr = runner.communicate()
                        return _runner_result(runner.returncode, stderr, exchange.code)
                    if time.monotonic() >= deadline:
                        break
                    server.handle_request()
                return "timeout"
            finally:
                if runner.poll() is None:
                    runner.kill()


def _outcome(requests: Sequence[Request], result: str) -> str:
    if not requests or requests[0] != Request(SOURCE, "POST", BODY):
        return "invalid_initial_request"
    if len(requests) == 1 and result == "redirect_refusal":
        return "explicit_refusal"
    if result != "success":
        return "unexpected_failure"
    if len(requests) != 2 or requests[1].path != TARGET:
        return "success_without_exactly_one_replay"
    method_changed = requests[1].method != "POST"
    body_changed = requests[1].body != BODY
    if method_changed and body_changed:
        return "success_with_changed_method_and_body"
    if method_changed:
        return "success_with_changed_method"
    return "success_with_changed_body" if body_changed else "preserved_replay"


def _probe(code: int) -> dict[str, Any]:
    exchange = Exchange(code)
    result = _run(exchange)
    outcome = _outcome(exchange.requests, result)
    return {
        "redirect_status": code,
        "runner_result": result,
        "outcome": outcome,
        "ok": outcome in ("explicit_refusal", "preserved_replay"),
        "requests": [
            {"path": req.path, "method": req.method, "body_bytes": len(req.body), "body_matches": req.body == BODY}
            for req in exchange.requests
        ],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.http_redirect_replay",
        description="Check the seat runner's POST method and exact body bytes across loopback redirects.",
        allow_abbrev=False,
    )
    parser.add_argument("--status", type=int, choices=CODES, help="probe one HTTP redirect status (default: both)")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless each POST is replayed intact or explicitly refused")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        probes = [_probe(code) for code in (CODES if args.status is None else (args.status,))]
        ok = all(row["ok"] for row in probes)
        text = canon({"ok": ok, "probes": probes}) if args.json else "\n".join(
            f"HTTP {row['redirect_status']}: {row['outcome']} (runner: {row['runner_result']})" for row in probes
        )
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    return int(args.strict and not ok)


def _capture(*argv: str) -> tuple[int, str, str]:
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_send(server: _Server, request: Request) -> tuple[int, str | None, bytes]:
    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=1)) as connection:
        connection.request(request.method, request.path, body=request.body)
        server.handle_request()
        with connection.getresponse() as response:
            return response.status, response.getheader("Location"), response.read(MAX_BODY)


def _dst_exchange(exchange: Exchange, replay: Request | None, result: str) -> str:
    with _Server(exchange) as server:
        status, location, data = _dst_send(server, Request(SOURCE, "POST", BODY))
        assert status == exchange.code and json.loads(data)["redirect_status"] == status
        assert location == TARGET
        if replay is not None:
            status, _, data = _dst_send(server, Request(location, replay.method, replay.body))
            assert status == 200 and json.loads(data) == {"ok": True}
    return result


def _dst_faults() -> None:
    for code in CODES:
        rng = Random(code)
        changed = bytearray(BODY)
        changed[rng.randrange(len(BODY))] ^= 1
        cases = (
            (None, "redirect_refusal", "explicit_refusal"),
            (None, "runner_error", "unexpected_failure"),
            (None, "success", "success_without_exactly_one_replay"),
            (Request(TARGET, "POST", BODY), "success", "preserved_replay"),
            (Request(TARGET, "GET", BODY), "success", "success_with_changed_method"),
            (Request(TARGET, "POST", b""), "success", "success_with_changed_body"),
            (Request(TARGET, "POST", bytes(changed)), "success", "success_with_changed_body"),
            (Request(TARGET, "GET", b""), "success", "success_with_changed_method_and_body"),
            (Request(TARGET, "POST", BODY), "redirect_refusal", "unexpected_failure"),
        )
        for replay, result, expected in cases:
            with patch(f"{__name__}._run", side_effect=lambda ex, r=replay, s=result: _dst_exchange(ex, r, s)):
                row = _probe(code)
            assert row["outcome"] == expected and row["runner_result"] == result
            assert row["ok"] == (expected in ("preserved_replay", "explicit_refusal"))
        assert _runner_result(1, b"connection failed", code) == "runner_error"
        other = 308 if code == 307 else 307
        assert _runner_result(1, _redirect_reply(other), code) == "runner_error"
        assert _outcome([], "redirect_refusal") == "invalid_initial_request"
        assert _outcome([Request(SOURCE, "POST", b"")], "redirect_refusal") == "invalid_initial_request"
        replay = Request(TARGET, "POST", BODY)
        assert _outcome([Request(SOURCE, "POST", BODY), replay, replay], "success") == "success_without_exactly_one_replay"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_faults()
    code, text, errors = _capture("--help")
    assert code == 0 and "--status" in text and not errors
    code, text, errors = _capture("--status", "302")
    assert code == 2 and not text and "error:" in errors
    code, text, errors = _capture("--strict", "--json")
    report = json.loads(text)
    assert code == 0 and not errors and report["ok"] and text == canon(report) + "\n"
    assert [row["redirect_status"] for row in report["probes"]] == list(CODES)
    for row in report["probes"]:
        assert row["outcome"] in ("explicit_refusal", "preserved_replay")
        assert all(req["method"] == "POST" and req["body_matches"] for req in row["requests"])
    with TemporaryDirectory(dir=root) as scratch:
        path = Path(scratch) / "nested" / "report.json"
        replay = Request(TARGET, "POST", b"altered")
        with patch(f"{__name__}._run", side_effect=lambda ex: _dst_exchange(ex, replay, "success")):
            code, text, errors = _capture("--status", "308", "--json", "--strict", "--out", str(path))
            assert code == 1 and not text and not errors
            failed = json.loads(path.read_text(encoding="utf-8"))
            assert not failed["ok"] and [row["redirect_status"] for row in failed["probes"]] == [308]
            assert failed["probes"][0]["outcome"] == "success_with_changed_body"
            code, text, errors = _capture("--status", "307")
            assert code == 0 and not errors and "HTTP 307: success_with_changed_body" in text


if __name__ == "__main__":
    raise SystemExit(main())
