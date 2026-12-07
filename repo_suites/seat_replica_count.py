from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any, Literal, TypedDict
from unittest.mock import patch

from .rt_common import canon
from .seat_dns_probe import MAX_SEATS, _seats
from .spec import RESERVED_SEATS, SEAT_RE, SOLO_SEAT

MAX_CONTAINERS = 256
MAX_ROW_BYTES = 2048
DOCKER_TIMEOUT = 10
PROJECT_LABEL = "com.docker.compose.project"
PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
CONTAINER_ID_RE = re.compile(r"[0-9a-f]{64}")
INVENTORY_FORMAT = (
    '[{{json .ID}},{{json .State}},'
    '{{json (printf "%.129s" (.Label "com.docker.compose.project"))}},'
    '{{json (printf "%.25s" (.Label "com.docker.compose.service"))}},'
    '{{json (printf "%.6s" (.Label "com.docker.compose.oneoff"))}}]'
)


class SeatResult(TypedDict):
    seat: str
    running_replicas: int
    status: Literal["missing", "singleton", "multiple"]


class Report(TypedDict):
    project: str
    ok: bool
    seats: list[SeatResult]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_replica_count",
        description="Count running, non-one-off Compose replicas for each requested seat.",
        epilog="The report uses container labels and state, never container names or replica ordinals.",
        allow_abbrev=False,
    )
    parser.add_argument("--project", required=True, help="exact Docker Compose project label")
    roster = parser.add_mutually_exclusive_group(required=True)
    roster.add_argument("--task-dir", type=Path, help="generated task directory containing task.toml")
    roster.add_argument("--seat", dest="seats", action="append", metavar="SERVICE", help="seat service; repeat for each seat")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 for any missing or multiple seat")
    parser.add_argument("--out", type=Path, help="also write the same report to this file")
    return parser


def _roster(task_dir: Path | None, seats: Sequence[str] | None) -> list[str]:
    if task_dir is not None:
        assert seats is None
        return _seats(task_dir)
    assert seats is not None
    if not 1 <= len(seats) <= MAX_SEATS or len(set(seats)) != len(seats):
        raise ValueError(f"expected 1..{MAX_SEATS} distinct --seat services")
    for seat in seats:
        if not SEAT_RE.fullmatch(seat) or (seat in RESERVED_SEATS and seat != SOLO_SEAT):
            raise ValueError("invalid --seat service")
    return sorted(seats)


def _check_output(output: Path | None, task_dir: Path | None) -> None:
    if output is not None and task_dir is not None and output.exists() and output.samefile(task_dir / "task.toml"):
        raise ValueError("--out must not overwrite the input task.toml")


def _inventory(project: str) -> bytes:
    assert PROJECT_RE.fullmatch(project)
    argv = [
        "docker", "ps", "--no-trunc",
        "--filter", "status=running",
        "--filter", f"label={PROJECT_LABEL}={project}",
        "--last", str(MAX_CONTAINERS + 1),
        "--format", INVENTORY_FORMAT,
    ]
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=DOCKER_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Docker inventory timed out") from exc
    if done.returncode != 0:
        raise ValueError(f"Docker inventory failed (exit {done.returncode})")
    return done.stdout


def _decode_row(line: bytes) -> tuple[str, str, str, str, str]:
    if len(line) > MAX_ROW_BYTES:
        raise ValueError("Docker inventory row exceeds the size limit")
    try:
        row = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("malformed Docker inventory row") from exc
    match row:
        case [str(cid), str(state), str(project), str(service), str(oneoff)] if CONTAINER_ID_RE.fullmatch(cid):
            return cid, state, project, service, oneoff
    raise ValueError("malformed Docker inventory row")


def _report(project: str, seats: list[str], raw: bytes) -> Report:
    assert 1 <= len(seats) <= MAX_SEATS
    if len(raw) > (MAX_CONTAINERS + 1) * (MAX_ROW_BYTES + 1):
        raise ValueError("Docker inventory exceeds the size limit")
    if raw and not raw.endswith(b"\n"):
        raise ValueError("incomplete Docker inventory")
    if raw.count(b"\n") > MAX_CONTAINERS:
        raise ValueError(f"Docker inventory exceeds {MAX_CONTAINERS} containers")
    counts = dict.fromkeys(seats, 0)
    seen: set[str] = set()
    for line in BytesIO(raw):
        cid, state, label, service, oneoff = _decode_row(line)
        if cid in seen:
            raise ValueError("duplicate container ID in Docker inventory")
        seen.add(cid)
        if label != project or service not in counts:
            continue
        if state in ("created", "paused", "restarting", "removing", "exited", "dead"):
            continue
        if state != "running":
            raise ValueError("unknown Docker container state")
        match oneoff.lower():
            case "" | "false":
                counts[service] += 1
            case "true":
                continue
            case _:
                raise ValueError("invalid Compose one-off label")
    rows: list[SeatResult] = []
    for seat in seats:
        count = counts[seat]
        rows.append({"seat": seat, "running_replicas": count,
                     "status": "missing" if count == 0 else "singleton" if count == 1 else "multiple"})
    return {"project": project, "ok": all(row["status"] == "singleton" for row in rows), "seats": rows}


def _text(report: Report) -> str:
    lines = [f"project={report['project']} ok={str(report['ok']).lower()}", "seat\trunning_replicas\tstatus"]
    lines.extend(f"{row['seat']}\t{row['running_replicas']}\t{row['status']}" for row in report["seats"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if not PROJECT_RE.fullmatch(args.project):
            raise ValueError("expected a Docker Compose project name")
        seats = _roster(args.task_dir, args.seats)
        _check_output(args.out, args.task_dir)
        report = _report(args.project, seats, _inventory(args.project))
        text = (canon(report) if args.json else _text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
    except (ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


_DST_PROJECT = "replica-dst"


def _dst_row(number: int, seat: str, state: str = "running", project: str = _DST_PROJECT, oneoff: str = "False") -> bytes:
    return (canon([f"{number:064x}", state, project, seat, oneoff]) + "\n").encode()


class _DstDocker:
    def __init__(self) -> None:
        self.raw = b""
        self.fault = ""

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv[:2] == ["docker", "ps"] and "--no-trunc" in argv
        assert "status=running" in argv and f"label={PROJECT_LABEL}={_DST_PROJECT}" in argv
        if self.fault == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if self.fault == "missing":
            raise FileNotFoundError("docker")
        return subprocess.CompletedProcess(argv, int(self.fault == "nonzero"), self.raw)

    def cli(self, argv: Sequence[str], calls: int = 1) -> tuple[int, str, str]:
        stdout, stderr = StringIO(), StringIO()
        with patch.object(subprocess, "run", side_effect=self.run) as probe, redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = main(argv)
            except SystemExit as exc:
                assert isinstance(exc.code, int)
                code = exc.code
        assert probe.call_count == calls
        return code, stdout.getvalue(), stderr.getvalue()


def _dst_reports(docker: _DstDocker, base: tuple[str, ...], scratch: Path) -> None:
    lines = [
        _dst_row(1, "alpha"),
        _dst_row(2, "alpha", oneoff="TrUe"),
        _dst_row(3, "p1", oneoff="TRUE"),
        _dst_row(4, "p1", state="exited"),
        _dst_row(5, "p1", state="paused"),
        _dst_row(6, "p2"),
        _dst_row(7, "p2"),
        _dst_row(8, "p2", state="restarting"),
        _dst_row(9, "main"),
        _dst_row(10, "p1", project=_DST_PROJECT + "-other"),
    ]
    expected = {
        "project": _DST_PROJECT, "ok": False,
        "seats": [
            {"seat": "alpha", "running_replicas": 1, "status": "singleton"},
            {"seat": "p1", "running_replicas": 0, "status": "missing"},
            {"seat": "p2", "running_replicas": 2, "status": "multiple"},
        ],
    }
    rendered = canon(expected) + "\n"
    rng = random.Random(0x5EED)
    for _ in range(4):
        rng.shuffle(lines)
        docker.raw = b"".join(lines)
        assert docker.cli((*base, "--json")) == (0, rendered, "")
    out = scratch / "nested" / "report.json"
    assert docker.cli((*base, "--json", "--strict", "--out", str(out))) == (1, rendered, "")
    assert out.read_bytes() == rendered.encode()
    code, text, errors = docker.cli(base)
    assert code == 0 and not errors
    assert all(row in text for row in ("alpha\t1\tsingleton", "p1\t0\tmissing", "p2\t2\tmultiple"))
    docker.raw = _dst_row(20, "alpha") + _dst_row(21, "p1", oneoff="") + _dst_row(22, "p2", oneoff="FALSE")
    code, output, errors = docker.cli((*base, "--json", "--strict"))
    healthy = json.loads(output)
    assert code == 0 and not errors and healthy["ok"]
    assert [row["running_replicas"] for row in healthy["seats"]] == [1, 1, 1]
    docker.raw = b""
    code, output, errors = docker.cli((*base, "--json", "--strict"))
    empty = json.loads(output)
    assert code == 1 and not errors and not empty["ok"]
    assert [row["status"] for row in empty["seats"]] == ["missing", "missing", "missing"]


def _dst_cli(docker: _DstDocker, base: tuple[str, ...], source: Path) -> None:
    docker.raw = _dst_row(30, "alpha") + _dst_row(31, "p2") + _dst_row(32, "p2") + _dst_row(33, "p1")
    selected = ("--project", _DST_PROJECT, "--seat", "p2", "--seat", "alpha", "--json")
    code, output, errors = docker.cli(selected)
    report = json.loads(output)
    assert code == 0 and not errors and [row["seat"] for row in report["seats"]] == ["alpha", "p2"]
    assert report["seats"][1]["status"] == "multiple"
    code, output, errors = docker.cli(("--help",), calls=0)
    assert code == 0 and not errors and all(flag in output for flag in ("--task-dir", "--seat", "--out"))
    invalid = ((), ("--project", _DST_PROJECT), (*base, "--seat", "alpha"), (*base, "--out", str(source)))
    for argv in invalid:
        code, output, errors = docker.cli(argv, calls=0)
        assert code == 2 and not output and "error:" in errors


def _dst_faults(docker: _DstDocker, base: tuple[str, ...], scratch: Path) -> None:
    failed_out = scratch / "failures" / "report.json"
    flags = (*base, "--json", "--out", str(failed_out))
    for fault in ("nonzero", "timeout", "missing"):
        docker.fault = fault
        code, output, errors = docker.cli(flags)
        assert code == 2 and not output and "error:" in errors and not failed_out.exists()
    docker.fault = ""
    valid = _dst_row(40, "alpha")
    docker.raw = b"".join(_dst_row(n, "alpha") for n in range(MAX_CONTAINERS))
    code, output, errors = docker.cli((*base, "--json", "--strict"))
    assert code == 1 and not errors and json.loads(output)["seats"][0]["running_replicas"] == MAX_CONTAINERS
    overflow = docker.raw + _dst_row(MAX_CONTAINERS, "alpha")
    for malformed in (b"not-json\n", valid[:-1], b"{}\n", b"\xff\n", valid * 2, overflow,
                      b"x" * MAX_ROW_BYTES + b"\n", _dst_row(40, "alpha", oneoff="invalid")):
        docker.raw = malformed
        code, output, errors = docker.cli(flags)
        assert code == 2 and not output and "error:" in errors and not failed_out.exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="seat-replica-dst-") as raw:
        scratch = Path(raw)
        task = scratch / "generated task"
        task.mkdir()
        source = task / "task.toml"
        source.write_text("[agents.p2]\n[agents.alpha]\n[agents.p1]\n", encoding="utf-8")
        docker = _DstDocker()
        base = ("--project", _DST_PROJECT, "--task-dir", str(task))
        _dst_reports(docker, base, scratch)
        _dst_cli(docker, base, source)
        _dst_faults(docker, base, scratch)


if __name__ == "__main__":
    raise SystemExit(main())
