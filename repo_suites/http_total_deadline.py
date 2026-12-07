from __future__ import annotations

import argparse
import io
import json
import math
import os
import random
import socket
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from . import rt_seat
from .rt_common import canon

SCHEMA = 1
CLIENT = "repo_suites.rt_seat"
PACES = ("prompt", "trickle", "stall")
MICROS = 1_000_000
BODY = b'{"ok":true}'
DEFAULT_BODY_BYTES = 64
MAX_BODY_BYTES = 4096
DEFAULT_GAP_RATIO = 0.5
MIN_GAP_RATIO = 0.001
MAX_GAP_RATIO = 0.999
MIN_SECONDS = 0.001
MAX_SECONDS = 86_400.0
STALL_FACTOR = 2
MAX_CONNECTIONS = 8
MAX_CASES = 64
DST_TIMEOUT = 2.0
DST_SEEDS = (0, 1, 2, 3, 5, 8, 13, 21)

Call = Callable[[Path, bytes], bool]


@dataclass(frozen=True)
class Options:
    gap_ratio: float = DEFAULT_GAP_RATIO
    body_bytes: int = DEFAULT_BODY_BYTES
    deadline: float | None = None


class _Clock:
    def __init__(self) -> None:
        self.micros = 0

    def now(self) -> float:
        return self.micros / MICROS

    def sleep(self, seconds: float) -> None:
        assert math.isfinite(seconds) and seconds >= 0
        self.micros += round(seconds * MICROS)


class _Stream(io.RawIOBase):
    def __init__(self, payload: bytes, gap: int, timeout: int | None, clock: _Clock) -> None:
        super().__init__()
        assert payload and gap >= 0 and (timeout is None or timeout > 0)
        self.payload = payload
        self.gap = gap
        self.timeout = timeout
        self.clock = clock
        self.delivered = 0
        self.timeouts = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any, /) -> int:
        if self.delivered == len(self.payload):
            return 0
        if self.timeout is not None and self.gap >= self.timeout:
            self.clock.micros += self.timeout
            self.timeouts += 1
            raise TimeoutError("timed out")
        self.clock.micros += self.gap
        buffer[0] = self.payload[self.delivered]
        self.delivered += 1
        return 1


class _Wire:
    def __init__(self, stream: _Stream) -> None:
        self.stream = stream
        self.request = bytearray()

    def settimeout(self, value: float | None) -> None:
        assert value is None or (math.isfinite(value) and value >= 0)
        self.stream.timeout = None if value is None else round(value * MICROS)

    def sendall(self, data: bytes) -> None:
        self.request += data

    def makefile(self, mode: str) -> io.BufferedReader:
        assert mode == "rb" and self.request.startswith(b"GET /")
        return io.BufferedReader(self.stream)

    def close(self) -> None:
        return None


def _response(body: bytes) -> bytes:
    head = (
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    )
    return head.encode("ascii") + body


def _gap(pace: str, ratio: float, timeout: int) -> int:
    if pace == "prompt":
        return 0
    if pace == "stall":
        return timeout * STALL_FACTOR
    gap = round(timeout * ratio)
    assert 0 < gap < timeout
    return gap


class _Exchange:
    def __init__(self, pace: str, ratio: float, body: bytes) -> None:
        assert pace in PACES and MIN_GAP_RATIO <= ratio <= MAX_GAP_RATIO
        self.pace = pace
        self.ratio = ratio
        self.payload = _response(body)
        self.clock = _Clock()
        self.streams: list[_Stream] = []
        self.read_timeout: int | None = None
        self.gap = 0

    def attach(self, connection: HTTPConnection) -> None:
        assert connection.sock is None and len(self.streams) < MAX_CONNECTIONS
        raw = connection.timeout
        known = raw is None or isinstance(raw, int | float)
        seconds = raw if known else socket.getdefaulttimeout()
        timeout = None if seconds is None else round(seconds * MICROS)
        assert timeout is None or MIN_SECONDS * MICROS <= timeout <= MAX_SECONDS * MICROS
        gap = 0 if timeout is None else _gap(self.pace, self.ratio, timeout)
        if not self.streams:
            self.read_timeout, self.gap = timeout, gap
        stream = _Stream(self.payload, gap, timeout, self.clock)
        self.streams.append(stream)
        connection.sock = cast("socket.socket", _Wire(stream))


def _call_request(_: Path, body: bytes) -> bool:
    status, payload = rt_seat.request("GET", "/probe")
    return status == 200 and payload == json.loads(body)


def _call_asset(output: Path, body: bytes) -> bool:
    rt_seat.asset(argparse.Namespace(name="probe.bin", output=output))
    return output.read_bytes() == body


CALLS: dict[str, Call] = {"request": _call_request, "asset": _call_asset}


def _finding(
    pace: str, success: bool, timeout: int | None, elapsed: int, deadline: int | None
) -> str | None:
    if timeout is None:
        return "no_read_timeout"
    assert deadline is not None and deadline > 0 and elapsed >= 0
    if elapsed > deadline:
        return "exceeded_total_deadline"
    if (pace == "prompt" and not success) or (pace == "stall" and success):
        return "control_failed"
    return None


def _seconds(micros: int | None) -> float | None:
    return None if micros is None else micros / MICROS


def _row(name: str, exchange: _Exchange, error: str | None, options: Options) -> dict[str, Any]:
    streams = exchange.streams
    assert 0 < len(streams) <= MAX_CONNECTIONS
    timeout = exchange.read_timeout
    deadline = timeout if options.deadline is None else round(options.deadline * MICROS)
    elapsed = exchange.clock.micros
    return {
        "call": name,
        "pace": exchange.pace,
        "connections": len(streams),
        "read_timeout_seconds": _seconds(timeout),
        "deadline_seconds": _seconds(deadline),
        "byte_gap_seconds": _seconds(exchange.gap),
        "response_bytes": len(exchange.payload),
        "delivered_bytes": streams[-1].delivered,
        "read_timeouts": sum(stream.timeouts for stream in streams),
        "elapsed_seconds": _seconds(elapsed),
        "client_success": error is None,
        "client_error": error,
        "finding": _finding(exchange.pace, error is None, timeout, elapsed, deadline),
    }


def probe(name: str, pace: str, call: Call, output: Path, options: Options) -> dict[str, Any]:
    assert name and not output.exists()
    assert len(BODY) <= options.body_bytes <= MAX_BODY_BYTES
    assert options.deadline is None or MIN_SECONDS <= options.deadline <= MAX_SECONDS
    body = BODY.ljust(options.body_bytes)
    exchange = _Exchange(pace, options.gap_ratio, body)
    env = {"RS_URL": "http://127.0.0.1", "SEAT_TOKEN": "probe"}
    with (
        patch.dict(os.environ, env),
        patch.object(HTTPConnection, "connect", autospec=True, side_effect=exchange.attach),
        patch.object(time, "monotonic", exchange.clock.now),
        patch.object(time, "sleep", exchange.clock.sleep),
    ):
        try:
            error = None if call(output, body) else "output_mismatch"
        except (rt_seat.Refused, OSError) as exc:
            error = type(exc).__name__
    return _row(name, exchange, error, options)


def build_report(
    calls: Mapping[str, Call], paces: Sequence[str], root: Path, options: Options
) -> dict[str, Any]:
    assert isinstance(root, Path) and 0 < len(calls) * len(paces) <= MAX_CASES
    root.mkdir(parents=True, exist_ok=True)
    rows = [
        probe(name, pace, call, root / f"{name}-{pace}.bin", options)
        for name, call in calls.items()
        for pace in paces
    ]
    findings = sum(row["finding"] is not None for row in rows)
    return {
        "schema": SCHEMA,
        "client": CLIENT,
        "ok": findings == 0,
        "finding_count": findings,
        "gap_ratio": options.gap_ratio,
        "body_bytes": options.body_bytes,
        "cases": rows,
    }


def _shown(value: float | None) -> str:
    return "none" if value is None else f"{value:g}s"


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"HTTP total-deadline probe: {report['client']} gap_ratio={report['gap_ratio']:g} "
        f"body_bytes={report['body_bytes']} finding_count={report['finding_count']}"
    ]
    for row in report["cases"]:
        lines.append(
            f"{row['call']}/{row['pace']}: read_timeout={_shown(row['read_timeout_seconds'])} "
            f"deadline={_shown(row['deadline_seconds'])} byte_gap={_shown(row['byte_gap_seconds'])} "
            f"bytes={row['delivered_bytes']}/{row['response_bytes']} "
            f"connections={row['connections']} read_timeouts={row['read_timeouts']} "
            f"elapsed={_shown(row['elapsed_seconds'])} client={row['client_error'] or 'success'} "
            f"finding={row['finding'] or 'none'}"
        )
    return "\n".join(lines)


def _bounded(kind: Callable[[str], float], low: float, high: float) -> Callable[[str], float]:
    message = f"must be a number from {low:g} to {high:g}"

    def parse(raw: str) -> float:
        try:
            value = kind(raw)
        except ValueError:
            raise argparse.ArgumentTypeError(message) from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(message)
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.http_total_deadline",
        description=(
            "Check on a simulated clock whether a seat runner HTTP call runs past its total "
            "deadline when each response byte arrives before the read timeout. Contacts no hub."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--call", choices=("all", *CALLS), default="all", help="runner call to probe")
    parser.add_argument("--pace", choices=("all", *PACES), default="all", help="response pacing fixture")
    parser.add_argument(
        "--gap-ratio", type=_bounded(float, MIN_GAP_RATIO, MAX_GAP_RATIO),
        default=DEFAULT_GAP_RATIO, metavar="RATIO",
        help="trickle gap before each response byte as a fraction of the call's read timeout (default: 0.5)",
    )
    parser.add_argument(
        "--body-bytes", type=_bounded(int, len(BODY), MAX_BODY_BYTES),
        default=DEFAULT_BODY_BYTES, metavar="N", help="response body size in bytes (default: 64)",
    )
    parser.add_argument(
        "--deadline", type=_bounded(float, MIN_SECONDS, MAX_SECONDS), metavar="SECONDS",
        help="total deadline for the call (default: the timeout that the call sets)",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a case has a finding")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    calls = CALLS if args.call == "all" else {args.call: CALLS[args.call]}
    paces = PACES if args.pace == "all" else (args.pace,)
    options = Options(args.gap_ratio, args.body_bytes, args.deadline)
    try:
        with tempfile.TemporaryDirectory(prefix="http-total-deadline-") as directory:
            report = build_report(calls, paces, Path(directory), options)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _invoke(*argv: str) -> tuple[int, str, str]:
    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _micros(seconds: float) -> int:
    return round(seconds * MICROS)


def _dst_check_row(row: Mapping[str, Any], ratio: float) -> None:
    timeout, deadline = _micros(row["read_timeout_seconds"]), _micros(row["deadline_seconds"])
    elapsed, gap = _micros(row["elapsed_seconds"]), _micros(row["byte_gap_seconds"])
    total, delivered = row["response_bytes"], row["delivered_bytes"]
    assert timeout > 0 and row["connections"] >= 1 and 0 <= delivered <= total
    assert row["client_success"] == (row["client_error"] is None)
    late = "exceeded_total_deadline" if elapsed > deadline else None
    if row["pace"] == "prompt":
        assert gap == 0 and elapsed == 0 and row["client_success"] and delivered == total
        assert row["finding"] is None
    elif row["pace"] == "stall":
        assert gap == timeout * STALL_FACTOR and delivered == 0 and row["read_timeouts"] >= 1
        assert elapsed >= timeout and not row["client_success"] and row["finding"] == late
    else:
        assert gap == round(timeout * ratio) and 0 < gap < timeout and row["finding"] == late
        if row["client_success"]:
            assert delivered == total and elapsed == total * gap and row["read_timeouts"] == 0


def _dst_runner(root: Path) -> None:
    path = root / "reports" / "all.json"
    code, text, errors = _invoke("--json", "--out", str(path))
    assert code == 0 and not errors and path.read_text(encoding="utf-8") == text
    report = json.loads(text)
    assert text == canon(report) + "\n" and report["schema"] == SCHEMA
    rows = report["cases"]
    assert [(row["call"], row["pace"]) for row in rows] == [(c, p) for c in CALLS for p in PACES]
    for row in rows:
        assert row["read_timeout_seconds"] == row["deadline_seconds"]
        _dst_check_row(row, DEFAULT_GAP_RATIO)
    count = sum(row["finding"] is not None for row in rows)
    assert report["finding_count"] == count and report["ok"] == (count == 0)
    assert _invoke("--strict", "--json") == (int(count > 0), text, "")
    code, text, errors = _invoke("--strict", "--json", "--deadline", str(MAX_SECONDS))
    assert code == 0 and not errors and json.loads(text)["ok"]
    code, text, errors = _invoke("--strict", "--gap-ratio", "0.001", "--body-bytes", "11",
                                 "--call", "asset", "--pace", "trickle")
    line = text.splitlines()[1]
    assert code == 0 and not errors and text.count("\n") == 2
    assert line.startswith("asset/trickle: ") and line.endswith("client=success finding=none")


def _dst_reader(timeout: float | None, patience: float | None = None, attempts: int = 1) -> Call:
    assert 1 <= attempts < MAX_CONNECTIONS

    def call(_: Path, body: bytes) -> bool:
        for attempt in range(attempts):
            connection = HTTPConnection("127.0.0.1", timeout=timeout)
            connection.request("GET", "/probe")
            if patience is not None:
                connection.sock.settimeout(patience)
            try:
                with connection.getresponse() as response:
                    return response.read() == body
            except TimeoutError:
                if attempt + 1 == attempts:
                    raise
                time.sleep(0.25)
        raise AssertionError("unreachable")

    return call


def _dst_bounded(_: Path, body: bytes) -> bool:
    deadline = time.monotonic() + DST_TIMEOUT
    connection = HTTPConnection("127.0.0.1", timeout=DST_TIMEOUT)
    connection.connect()
    wire = connection.sock
    wire.sendall(b"GET /probe HTTP/1.1\r\n\r\n")
    received = bytearray()
    with wire.makefile("rb") as reader:
        for _step in range(MAX_BODY_BYTES * 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("total deadline")
            wire.settimeout(remaining)
            chunk = reader.read1(1)
            if not chunk:
                break
            received += chunk
    return received == _response(body)


def _dst_cases(call: Call, root: Path, options: Options) -> dict[str, dict[str, Any]]:
    report = build_report({"dst": call}, PACES, root, options)
    return {row["pace"]: row for row in report["cases"]}


def _dst_clients(root: Path) -> None:
    rows = _dst_cases(_dst_reader(DST_TIMEOUT), root / "per-read", Options())
    assert [rows[pace]["finding"] for pace in PACES] == [None, "exceeded_total_deadline", None]
    assert rows["trickle"]["client_success"] and rows["trickle"]["byte_gap_seconds"] == 1.0
    assert rows["trickle"]["elapsed_seconds"] == float(rows["trickle"]["response_bytes"])
    assert rows["stall"]["elapsed_seconds"] == DST_TIMEOUT and rows["stall"]["read_timeouts"] == 1
    rows = _dst_cases(_dst_reader(DST_TIMEOUT), root / "small", Options(MIN_GAP_RATIO, len(BODY)))
    assert not any(row["finding"] for row in rows.values()) and rows["trickle"]["client_success"]
    rows = _dst_cases(_dst_bounded, root / "bounded", Options())
    assert not any(row["finding"] for row in rows.values()) and rows["prompt"]["client_success"]
    assert rows["trickle"]["client_error"] == rows["stall"]["client_error"] == "TimeoutError"
    assert rows["trickle"]["elapsed_seconds"] == DST_TIMEOUT and rows["trickle"]["delivered_bytes"] == 1
    for label, deadline in (("unbounded", None), ("unbounded-deadline", 5.0)):
        rows = _dst_cases(_dst_reader(None), root / label, Options(deadline=deadline))
        for row in rows.values():
            assert row["finding"] == "no_read_timeout" and row["read_timeout_seconds"] is None
            assert row["deadline_seconds"] == deadline and row["client_success"]
    rows = _dst_cases(_dst_reader(DST_TIMEOUT, patience=1_000.0), root / "patient", Options())
    assert rows["stall"]["client_success"] and rows["stall"]["finding"] == "exceeded_total_deadline"
    patient = Options(deadline=MAX_SECONDS)
    rows = _dst_cases(_dst_reader(DST_TIMEOUT, patience=1_000.0), root / "patient-late", patient)
    assert [rows[pace]["finding"] for pace in PACES] == [None, None, "control_failed"]
    rows = _dst_cases(_dst_reader(DST_TIMEOUT, attempts=3), root / "retry", Options())
    stall = rows["stall"]
    assert stall["connections"] == stall["read_timeouts"] == 3 and stall["elapsed_seconds"] == 6.5
    assert stall["finding"] == "exceeded_total_deadline" and not stall["client_success"]


def _dst_reset(limit: int) -> Callable[[_Stream, Any], int]:
    original = _Stream.readinto

    def readinto(stream: _Stream, buffer: Any) -> int:
        if stream.delivered >= limit:
            raise ConnectionResetError("injected reset")
        return original(stream, buffer)

    return readinto


def _dst_seed(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    options = Options(rng.randrange(1, 1000) / 1000, rng.randrange(len(BODY), 513))
    total = len(_response(BODY.ljust(options.body_bytes)))
    limit = rng.randrange(1, total)
    first = build_report(CALLS, PACES, root / "first", options)
    assert canon(first) == canon(build_report(CALLS, PACES, root / "again", options))
    for row in first["cases"]:
        assert row["response_bytes"] == total
        _dst_check_row(row, options.gap_ratio)
    bounded = _dst_cases(_dst_bounded, root / "bounded", options)
    assert not any(row["finding"] for row in bounded.values())
    assert all(_micros(row["elapsed_seconds"]) <= _micros(DST_TIMEOUT) for row in bounded.values())
    plain = _dst_cases(_dst_reader(DST_TIMEOUT), root / "plain", options)["trickle"]
    gap = round(_micros(DST_TIMEOUT) * options.gap_ratio)
    late = total * gap > _micros(DST_TIMEOUT)
    assert plain["client_success"] and _micros(plain["elapsed_seconds"]) == total * gap
    assert plain["finding"] == ("exceeded_total_deadline" if late else None)
    with patch.object(_Stream, "readinto", _dst_reset(limit)):
        faulted = build_report(CALLS, PACES, root / "reset", options)
    for row in faulted["cases"]:
        assert not row["client_success"] and row["connections"] == 1
        elapsed, step = _micros(row["elapsed_seconds"]), _micros(row["byte_gap_seconds"])
        deadline = _micros(row["deadline_seconds"])
        if row["pace"] == "stall":
            assert row["read_timeouts"] == 1 and row["delivered_bytes"] == 0 and row["finding"] is None
            continue
        assert row["delivered_bytes"] == limit and elapsed == limit * step and row["read_timeouts"] == 0
        expected = "control_failed" if row["pace"] == "prompt" else None
        assert row["finding"] == ("exceeded_total_deadline" if elapsed > deadline else expected)


def _dst_flags(root: Path) -> None:
    code, text, errors = _invoke("--help")
    assert code == 0 and not errors
    assert all(flag in text for flag in ("--call", "--pace", "--gap-ratio", "--body-bytes",
                                         "--deadline", "--json", "--strict", "--out"))
    invalid = (
        ("--call", "missing"), ("--pace", "missing"), ("--gap-ratio", "0"), ("--gap-ratio", "1"),
        ("--gap-ratio", "nan"), ("--gap-ratio", "x"), ("--body-bytes", "10"),
        ("--body-bytes", "4097"), ("--body-bytes", "1.5"), ("--deadline", "0"),
        ("--deadline", "inf"), ("--deadline", "-1"), ("--gap",), ("extra",),
    )
    for argv in invalid:
        code, text, errors = _invoke(*argv)
        assert code == 2 and not text and "error:" in errors, argv
    blocker = root / "blocker"
    blocker.write_text("", encoding="utf-8")
    code, text, errors = _invoke("--out", str(blocker / "report.txt"))
    assert code == 2 and not text and "error:" in errors
    args = build_parser().parse_args(())
    assert (args.call, args.pace, args.deadline, args.out) == ("all", "all", None, None)
    assert (args.gap_ratio, args.body_bytes) == (DEFAULT_GAP_RATIO, DEFAULT_BODY_BYTES)
    assert not args.json and not args.strict


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    clock = (time.monotonic, time.sleep)
    with tempfile.TemporaryDirectory(dir=root) as directory:
        work = Path(directory)
        _dst_runner(work / "runner")
        _dst_clients(work / "clients")
        for seed in DST_SEEDS:
            _dst_seed(work / f"seed-{seed}", seed)
        _dst_flags(work)
    assert clock == (time.monotonic, time.sleep)
    assert _finding("trickle", True, None, 0, None) == "no_read_timeout"
    assert _finding("trickle", True, 5, 6, 5) == "exceeded_total_deadline"
    assert _finding("trickle", False, 5, 5, 5) is None
    assert _finding("prompt", False, 5, 0, 5) == _finding("stall", True, 5, 5, 5) == "control_failed"


if __name__ == "__main__":
    raise SystemExit(main())
