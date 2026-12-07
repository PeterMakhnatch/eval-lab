from __future__ import annotations

import argparse
import json
import os
import re
import selectors
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .rt_common import canon

FIXTURES: dict[str, tuple[tuple[str, int], ...]] = {
    "UTC": (("2024-01-01T00:00:00Z", 0),),
    "America/New_York": (
        ("2024-03-10T06:59:59Z", -18000), ("2024-03-10T07:00:00Z", -14400),
        ("2024-11-03T05:59:59Z", -14400), ("2024-11-03T06:00:00Z", -18000),
    ),
    "Europe/London": (
        ("2024-03-31T00:59:59Z", 0), ("2024-03-31T01:00:00Z", 3600),
        ("2024-10-27T00:59:59Z", 3600), ("2024-10-27T01:00:00Z", 0),
    ),
    "Australia/Lord_Howe": (
        ("2024-04-06T14:59:59Z", 39600), ("2024-04-06T15:00:00Z", 37800),
        ("2024-10-05T15:29:59Z", 37800), ("2024-10-05T15:30:00Z", 39600),
    ),
    "Asia/Kathmandu": (("2024-01-01T00:00:00Z", 20700),),
}
MAX_SEATS = 64
CONTAINER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")


_PROBE_TIMEOUT_SECONDS = 15
_PROBE_MAX_REPLY_BYTES = 16384
_PROBE_SOURCE = """
import json
import struct
import sys
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

request = json.loads(sys.argv[1])
result = {}
for key, instants in request.items():
    utc = [datetime.fromisoformat(instant[:-1] + '+00:00') for instant in instants]
    try:
        zone = ZoneInfo(key)
        result[key] = [int(dt.astimezone(zone).utcoffset().total_seconds()) for dt in utc]
    except ZoneInfoNotFoundError:
        result[key] = None
    except (AssertionError, EOFError, IndexError, OSError, OverflowError, ValueError, struct.error):
        result[key] = 'zone_error'
print(json.dumps(result))
"""


def _read_probe_reply(process: subprocess.Popen[bytes], deadline: float) -> bytearray:
    assert process.stdout is not None
    reply = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        for _ in range(_PROBE_MAX_REPLY_BYTES + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise ValueError("probe timed out")
            capacity = _PROBE_MAX_REPLY_BYTES + 1 - len(reply)
            chunk = os.read(process.stdout.fileno(), min(4096, capacity))
            if not chunk:
                return reply
            reply.extend(chunk)
            if len(reply) > _PROBE_MAX_REPLY_BYTES:
                raise ValueError("probe reply too large")
    raise ValueError("probe reply too large")


def _unique_probe_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate probe key")
        result[key] = value
    return result


def _decode_probe_reply(reply: bytearray, request: dict[str, list[str]]) -> dict[str, list[int] | None | str]:
    try:
        payload = json.loads(reply.decode("utf-8"), object_pairs_hook=_unique_probe_keys)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid probe JSON") from exc
    if not isinstance(payload, dict) or payload.keys() != request.keys():
        raise ValueError("probe returned unexpected zones")
    result: dict[str, list[int] | None | str] = {}
    for key, instants in request.items():
        value = payload[key]
        if (
            value is None
            or value == "zone_error"
            or (
                isinstance(value, list)
                and len(value) == len(instants)
                and all(type(offset) is int and -86400 < offset < 86400 for offset in value)
            )
        ):
            result[key] = value
        else:
            raise ValueError(f"invalid probe result for {key}")
    return result


def _observe(seat: str | None, zones: Sequence[str]) -> dict[str, list[int] | None | str]:
    request = {zone: [utc for utc, _ in FIXTURES[zone]] for zone in zones}
    if seat is None:
        command = [sys.executable]
    else:
        if not seat or seat.startswith("-"):
            raise ValueError("invalid container name")
        command = ["docker", "exec", seat, "python3"]
    command.extend(["-c", _PROBE_SOURCE, json.dumps(request)])
    deadline = time.monotonic() + _PROBE_TIMEOUT_SECONDS
    try:
        with subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as process:
            try:
                reply = _read_probe_reply(process, deadline)
                status = process.wait(timeout=max(0, deadline - time.monotonic()))
                if status != 0:
                    raise ValueError(f"probe exited with status {status}")
            finally:
                if process.poll() is None:
                    process.kill()
    except subprocess.TimeoutExpired as exc:
        raise ValueError("probe timed out") from exc
    except OSError as exc:
        raise ValueError(f"probe transport failed: {exc.strerror or type(exc).__name__}") from exc
    return _decode_probe_reply(reply, request)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.zoneinfo_preflight",
        description="Check seat IANA zone data against fixed UTC transition fixtures.",
    )
    parser.add_argument("--seat", action="append", metavar="CONTAINER",
                        help="running Docker seat container to probe; repeat for each seat. "
                             "Omit to probe the current environment only.")
    parser.add_argument("--zone", action="append", choices=sorted(FIXTURES),
                        help="require this zone; repeat to select several (default: all fixtures)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any seat fails")
    return parser


def _zone_report(zone: str, observed: list[int] | None | str) -> dict[str, Any]:
    fixtures = FIXTURES[zone]
    mismatches = []
    if isinstance(observed, list):
        for (utc, expected), actual in zip(fixtures, observed, strict=True):
            if expected != actual:
                mismatches.append({"utc": utc, "expected_seconds": expected, "actual_seconds": actual})
        status = "incorrect_offset" if mismatches else "ok"
    else:
        assert observed is None or observed == "zone_error"
        status = "missing_zone" if observed is None else "zone_error"
    return {"zone": zone, "status": status, "mismatches": mismatches}


def _seat_report(seat: str | None, zones: Sequence[str]) -> dict[str, Any]:
    assert 0 < len(zones) <= len(FIXTURES)
    label = "local" if seat is None else seat
    try:
        observed = _observe(seat, zones)
    except ValueError as exc:
        return {"seat": label, "status": "probe_error", "error": str(exc), "zones": []}
    rows = [_zone_report(zone, observed[zone]) for zone in zones]
    status = "ok" if all(row["status"] == "ok" for row in rows) else "failed"
    return {"seat": label, "status": status, "error": None, "zones": rows}


def build_report(seats: Sequence[str] = (), zones: Sequence[str] = ()) -> dict[str, Any]:
    if len(seats) > MAX_SEATS or len(zones) > len(FIXTURES):
        raise ValueError("too many seats or zones")
    if any(not CONTAINER.fullmatch(seat) for seat in seats):
        raise ValueError("invalid Docker container name or ID")
    if len(set(seats)) != len(seats) or len(set(zones)) != len(zones):
        raise ValueError("duplicate seat or zone")
    if any(zone not in FIXTURES for zone in zones):
        raise ValueError("no transition fixtures for the requested zone")
    required = sorted(zones or FIXTURES)
    rows = [_seat_report(seat, required) for seat in sorted(seats)] if seats else [_seat_report(None, required)]
    return {"schema": 1, "ok": all(row["status"] == "ok" for row in rows), "seats": rows}


def format_text(report: dict[str, Any]) -> str:
    lines = [f"Zoneinfo preflight: {'PASS' if report['ok'] else 'FAIL'}"]
    for seat in report["seats"]:
        lines.append(f"{seat['seat']}: {seat['status']}" + (f": {seat['error']}" if seat['error'] else ""))
        for zone in seat["zones"]:
            lines.append(f"  {zone['zone']}: {zone['status']}")
            for row in zone["mismatches"]:
                lines.append(f"    {row['utc']}: expected {row['expected_seconds']} s, got {row['actual_seconds']} s")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.seat or (), args.zone or ())
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_zonefiles(root: Path) -> None:
    import struct
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    header = b"TZif" + bytes(16) + struct.pack(">6I", 0, 0, 0, 2, 2, 8)
    transitions = struct.pack(">2i2B", 1710054000, 1730613600, 1, 0)
    offsets = struct.pack(">i2Bi2B", -18000, 0, 0, -14400, 1, 4) + b"EST\x00EDT\x00"
    with TemporaryDirectory(dir=root) as raw:
        db = Path(raw).resolve()
        for name in ("America/New_York", "Asia/Kathmandu"):
            path = db / name
            path.parent.mkdir()
            path.write_bytes(header + transitions + offsets)
        (db / "UTC").write_bytes(b"not a TZif file")
        popen = subprocess.Popen

        def simulated_exec(command: list[str], *, stdin: int, stdout: int, stderr: int) -> subprocess.Popen[bytes]:
            assert command[:4] == ["docker", "exec", "seat-a", "python3"]
            env = {**os.environ, "PYTHONTZPATH": str(db), "PYTHONPATH": ""}
            argv = [sys.executable, "-S", "-P", *command[4:]]
            return popen(argv, env=env, stdin=stdin, stdout=stdout, stderr=stderr)

        with patch.object(subprocess, "Popen", new=simulated_exec):
            seat = build_report(("seat-a",))["seats"][0]
    assert seat["status"] == "failed" and seat["error"] is None
    zones = {row["zone"]: row for row in seat["zones"]}
    assert zones["America/New_York"]["status"] == "ok"
    assert zones["Australia/Lord_Howe"]["status"] == zones["Europe/London"]["status"] == "missing_zone"
    assert zones["UTC"]["status"] == "zone_error"
    assert zones["Asia/Kathmandu"]["mismatches"] == [
        {"utc": "2024-01-01T00:00:00Z", "expected_seconds": 20700, "actual_seconds": -18000}
    ]


def _dst_invoke(args: Sequence[str], observe) -> tuple[int, str, str]:
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO
    from unittest.mock import patch

    with (
        patch.object(sys.modules[__name__], '_observe', side_effect=observe),
        redirect_stdout(StringIO()) as output,
        redirect_stderr(StringIO()) as errors,
    ):
        try:
            code = main(args)
        except SystemExit as exc:
            code = exc.code
    assert isinstance(code, int)
    return code, output.getvalue(), errors.getvalue()


def _dst_offsets(zones: Sequence[str]) -> dict[str, list[int] | None | str]:
    return {zone: [offset for _, offset in FIXTURES[zone]] for zone in zones}


def _dst_local(root: Path) -> None:
    def observe(seat, zones):
        assert seat is None and set(zones) == set(FIXTURES)
        return _dst_offsets(zones)

    with tempfile.TemporaryDirectory(dir=root) as temporary:
        target = Path(temporary) / 'report.json'
        code, output, errors = _dst_invoke(['--strict', '--json', '--out', str(target)], observe)
        assert code == 0 and not errors and output == target.read_text(encoding='utf-8')
    assert json.loads(output) == {
        'schema': 1, 'ok': True, 'seats': [{
            'seat': 'local', 'status': 'ok', 'error': None,
            'zones': [{'zone': zone, 'status': 'ok', 'mismatches': []} for zone in sorted(FIXTURES)],
        }],
    }

    def unexpected(seat, zones):
        raise AssertionError('invalid or help CLI must not probe')

    code, output, errors = _dst_invoke(['--help'], unexpected)
    assert code == 0 and not errors and all(flag in output for flag in ('--seat', '--zone', '--json', '--strict', '--out'))
    for args in (['--zone', 'Invalid/Zone'], ['--zone', 'UTC', '--zone', 'UTC'], ['--seat=-i']):
        code, output, errors = _dst_invoke(args, unexpected)
        assert code == 2 and not output and 'error:' in errors


def _dst_mixed() -> None:
    mutations = {'America/New_York': (1, 1), 'Asia/Kathmandu': (0, -1800), 'Australia/Lord_Howe': (0, 1800)}
    calls: list[str] = []

    def observe(seat, zones):
        assert isinstance(seat, str)
        calls.append(seat)
        assert set(zones) == set(FIXTURES)
        if seat == 'a-transport':
            raise ValueError('DST transport fault')
        values = _dst_offsets(zones)
        if seat == 'm-mixed':
            values['Europe/London'] = None
            values['UTC'] = 'zone_error'
            for zone, (index, delta) in mutations.items():
                offsets = values[zone]
                assert isinstance(offsets, list)
                offsets[index] += delta
        return values

    args = ['--seat', 'z-healthy', '--seat', 'a-transport', '--seat', 'm-mixed']
    code, output, errors = _dst_invoke([*args, '--json', '--strict'], observe)
    assert code == 1 and not errors and calls == ['a-transport', 'm-mixed', 'z-healthy']
    report = json.loads(output)
    assert report['schema'] == 1 and report['ok'] is False
    transport, mixed, healthy = report['seats']
    assert transport['seat'] == 'a-transport' and transport['status'] == 'probe_error'
    assert 'DST transport fault' in transport['error']
    assert transport['zones'] == [] and healthy['status'] == 'ok'
    assert mixed['seat'] == 'm-mixed' and mixed['status'] == 'failed'
    rows = {row['zone']: row for row in mixed['zones']}
    assert rows['Europe/London']['status'] == 'missing_zone' and rows['UTC']['status'] == 'zone_error'
    for zone, (index, delta) in mutations.items():
        utc, offset = FIXTURES[zone][index]
        assert rows[zone]['status'] == 'incorrect_offset'
        assert rows[zone]['mismatches'] == [{'utc': utc, 'expected_seconds': offset, 'actual_seconds': offset + delta}]
    calls.clear()
    code, output, errors = _dst_invoke(args, observe)
    assert code == 0 and not errors and calls == ['a-transport', 'm-mixed', 'z-healthy']
    assert 'm-mixed: failed' in output and 'z-healthy: ok' in output and 'a-transport: probe_error' in output
    assert 'Europe/London: missing_zone' in output and 'America/New_York: incorrect_offset' in output
    utc, offset = FIXTURES['America/New_York'][1]
    assert f'{utc}: expected {offset} s, got {offset + 1} s' in output


def _dst_replay(seed: int) -> None:
    import random

    rng = random.Random(seed)
    seats = sorted(rng.sample(['alpha', 'beta', 'gamma', 'delta'], rng.randint(1, 4)))
    zones = sorted(rng.sample(sorted(FIXTURES), rng.randint(1, len(FIXTURES))))
    victim, zone = rng.choice(seats), rng.choice(zones)
    index = rng.randrange(len(FIXTURES[zone]))
    utc, offset = FIXTURES[zone][index]

    def observe(seat, requested):
        assert seat in seats and set(requested) == set(zones)
        values = _dst_offsets(requested)
        if seat == victim:
            offsets = values[zone]
            assert isinstance(offsets, list)
            offsets[index] += 1
        return values

    args = ['--json', '--strict']
    for flag, selected in (('--seat', seats), ('--zone', zones)):
        rng.shuffle(selected)
        args.extend(arg for item in selected for arg in (flag, item))
    code, output, errors = _dst_invoke(args, observe)
    report = json.loads(output)
    assert code == 1 and not errors and not report['ok']
    assert [row['seat'] for row in report['seats'] if row['status'] != 'ok'] == [victim]
    failures = [(row['zone'], row['mismatches']) for seat in report['seats'] for row in seat['zones'] if row['status'] != 'ok']
    assert failures == [(zone, [{'utc': utc, 'expected_seconds': offset, 'actual_seconds': offset + 1}])]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_zonefiles(root)
    _dst_local(root)
    _dst_mixed()
    for seed in range(6):
        _dst_replay(seed)


if __name__ == "__main__":
    raise SystemExit(main())
