from __future__ import annotations

import argparse
import errno
import fnmatch
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon
from .seat_stdio_probe import (
    DEFAULT_TIMEOUT,
    LOCAL_SEAT,
    MAX_SEATS,
    MAX_TIMEOUT,
    SEAT_PYTHON,
    Seat,
    _capture,
    _compose_seats,
    _exit_text,
    _select_seats,
    _timeout,
    _via_seats,
)

SCHEMA = 1
MAX_ARGS = 128
MAX_ARG_BYTES = 4096
MAX_OUTPUT = 1 << 20
MAX_RECEIVED = 1 << 16
MAX_SHOWN = 8
MARK_PREFIX = "SEAT-ARGV-"
TOKEN_RE = re.compile(r"[0-9a-f]{16}")
REPORT_RE = re.compile(rb"(SEAT-ARGV-[0-9a-f]{16}) n=([0-9]{1,7}) args=([0-9a-f,]*)")
HEX_RE = re.compile(r"(?:[0-9a-f]{2})*")
EXPANDABLE = frozenset("*?[~$`")
STATUSES = ("ok", "launch_failed", "timeout", "no_report", "lost", "split", "expanded", "altered", "extra")
ARG_STATUSES = ("lost", "split", "expanded", "altered", "extra")
UNLAUNCHED = ("launch_failed", "timeout")
CHILD_FLAGS = ("-I", "-S", "-")
CHILD_SOURCE = (
    "import os, sys\n"
    "args = sys.argv[1:] or ['-']\n"
    "body = ','.join(os.fsencode(arg).hex() for arg in args[1:])\n"
    "print(f'{args[0]} n={len(args) - 1} args={body}', flush=True)\n"
).encode("ascii")
CASES = (
    ("empty", ""), ("blank", " "), ("inner_space", "seat arg"), ("tab", "seat\targ"),
    ("newline", "seat\narg"), ("edge_space", "  padded  "), ("star", "*"), ("question", "?"),
    ("bracket", "[ab]*"), ("tilde", "~"), ("dollar", "$HOME"), ("quotes", "'\"\\"),
    ("dashes", "--"), ("option", "-c"), ("unicode", "seat-\u00e9"), ("empty_last", ""),
)
DST_SEEDS = (1, 7, 42, 2024, 31337)
DST_STEPS = 24
DST_FILES = ("ab1", "b", "seat.txt")
DST_HOME = "/home/seat"
DST_PROCESS = {
    "launch_enoent": ("launch_failed", "ENOENT"), "launch_denied": ("launch_failed", "EACCES"),
    "timeout": ("timeout", "no_exit_before_deadline"), "silent": ("no_report", "exit:127"),
    "flood": ("no_report", "output_truncated"), "foreign_marker": ("no_report", "exit:0"),
    "garbled": ("no_report", "exit:0"), "crlf": ("ok", None), "banner": ("ok", None),
}
DST_LAUNCH_ERRNO = {"launch_enoent": errno.ENOENT, "launch_denied": errno.EACCES}
DST_UNQUOTED = "sh -c 'exec $@' sh"

Runner = Callable[[Sequence[str], bytes, float], tuple[int, bytes]]
Case = tuple[str, str]


class Plan(NamedTuple):
    python: str
    cases: tuple[Case, ...]
    timeout: float


class Ops(NamedTuple):
    run: Runner
    token: Callable[[], str]


class Probe(TypedDict):
    seat: str
    launcher: list[str]
    status: str
    cause: str | None
    index: int | None
    sent: str | None
    received: list[str] | None
    received_count: int | None
    returncode: int | None



def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_argv_roundtrip",
        description="Launch a probe child the way a seat command runs and pass it empty strings, whitespace and literal "
        "globs. Report the first argument that the launcher lost, split, expanded or altered on the way.",
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error. "
        "Literal globs are matched against the seat's working directory, so a glob that matches nothing can hide expansion.",
    )
    parser.add_argument("--task-dir", type=Path, help="generated task directory; probes each seat in task.toml through docker compose exec -T")
    parser.add_argument("--project", help="running Docker Compose project for --task-dir")
    parser.add_argument("--via", dest="vias", action="append", metavar="COMMAND", help="launcher placed before the child, split by shell quoting (repeatable; default: launch the child directly)")
    parser.add_argument("--python", help=f"child interpreter (default: this interpreter, or {SEAT_PYTHON} behind a launcher)")
    parser.add_argument("--arg", dest="values", action="append", metavar="VALUE", help=f"probe argument that replaces the built-in cases (repeatable, at most {MAX_ARGS}; write --arg=VALUE for values that start with -)")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds per seat, in (0, 60]")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any seat fails")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _run_process(argv: Sequence[str], payload: bytes, timeout: float, cwd: Path | None = None) -> tuple[int, bytes]:
    assert argv and math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    done = subprocess.run(
        list(argv), input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=timeout, check=False, start_new_session=True, cwd=cwd,
    )
    return done.returncode, done.stdout[: MAX_OUTPUT + 1]


REAL_OPS = Ops(_run_process, lambda: os.urandom(8).hex())


def _encode(value: str) -> bytes:
    return value.encode("utf-8", "surrogateescape")


def _report_line(marker: str, args: Sequence[str]) -> bytes:
    body = ",".join(_encode(arg).hex() for arg in args)
    return f"{marker} n={len(args)} args={body}".encode("ascii")


def _decode(body: bytes, count: int) -> list[str] | None:
    if count > MAX_RECEIVED:
        return None
    if count == 0:
        return [] if not body else None
    parts = body.decode("ascii").split(",")
    if len(parts) != count or not all(HEX_RE.fullmatch(part) for part in parts):
        return None
    return [bytes.fromhex(part).decode("utf-8", "surrogateescape") for part in parts]


def _parse_report(stdout: bytes, marker: bytes) -> list[str] | None:
    assert len(stdout) <= MAX_OUTPUT + 1
    for line in stdout.split(b"\n"):
        match = REPORT_RE.fullmatch(line.removesuffix(b"\r"))
        if match is not None and match[1] == marker:
            return _decode(match[3], int(match[2]))
    return None


def first_loss(sent: Sequence[str], got: Sequence[str]) -> tuple[str, int] | None:
    limit = min(len(sent), len(got))
    index = next((position for position in range(limit) if sent[position] != got[position]), limit)
    if index == len(sent) == len(got):
        return None
    if index == len(got):
        return "lost", index
    if index == len(sent):
        return "extra", index
    value, seen = sent[index], got[index]
    words = value.split()
    if not words:
        return ("lost" if seen.strip() else "altered"), index
    if words != [value] and list(got[index : index + len(words)]) == words:
        return "split", index
    if EXPANDABLE.intersection(value):
        return "expanded", index
    if list(got[index:]) == list(sent[index + 1 :]):
        return "lost", index
    return "altered", index


def _shown(status: str, index: int, sent: Sequence[str], got: Sequence[str]) -> list[str]:
    tail = list(got[index : index + MAX_SHOWN])
    if status == "lost":
        return []
    if status == "split":
        return tail[: len(sent[index].split())]
    if status in ("altered", "extra"):
        return tail[:1]
    following = sent[index + 1] if index + 1 < len(sent) else None
    if following is not None and following in tail[1:]:
        return tail[: tail.index(following, 1)]
    return tail


def _checked(row: Probe, plan: Plan) -> Probe:
    status = row["status"]
    assert status in STATUSES
    assert (row["cause"] is None) == (status == "ok")
    assert (status not in UNLAUNCHED) == (row["returncode"] is not None)
    assert (status not in (*UNLAUNCHED, "no_report")) == (row["received_count"] is not None)
    assert (status in ARG_STATUSES) == (row["index"] is not None) == (row["received"] is not None)
    assert (status in ARG_STATUSES and status != "extra") == (row["sent"] is not None)
    if row["index"] is not None and row["received"] is not None:
        bound = len(plan.cases) if status == "extra" else len(plan.cases) - 1
        assert 0 <= row["index"] <= bound and len(row["received"]) <= MAX_SHOWN
    if status == "ok":
        assert row["received_count"] == len(plan.cases)
    return row


def _apply_loss(row: Probe, cases: Sequence[Case], got: Sequence[str]) -> None:
    sent = [value for _, value in cases]
    row["received_count"] = len(got)
    loss = first_loss(sent, got)
    if loss is None:
        row["status"] = "ok"
        return
    status, index = loss
    row["status"], row["index"] = status, index
    row["cause"] = "after_last" if status == "extra" else cases[index][0]
    row["sent"] = None if status == "extra" else sent[index]
    row["received"] = _shown(status, index, sent, got)


def probe_seat(seat: Seat, plan: Plan, ops: Ops) -> Probe:
    token = ops.token()
    assert TOKEN_RE.fullmatch(token), token
    marker = MARK_PREFIX + token
    argv = [*seat.launcher, plan.python, *CHILD_FLAGS, marker, *(value for _, value in plan.cases)]
    row: Probe = {
        "seat": seat.name, "launcher": list(seat.launcher), "status": "launch_failed", "cause": None,
        "index": None, "sent": None, "received": None, "received_count": None, "returncode": None,
    }
    try:
        code, stdout = ops.run(argv, CHILD_SOURCE, plan.timeout)
    except subprocess.TimeoutExpired:
        row["status"], row["cause"] = "timeout", "no_exit_before_deadline"
        return _checked(row, plan)
    except OSError as exc:
        row["cause"] = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
        return _checked(row, plan)
    row["returncode"] = code
    got = _parse_report(stdout, marker.encode("ascii"))
    if got is None:
        row["status"] = "no_report"
        row["cause"] = "output_truncated" if len(stdout) > MAX_OUTPUT else _exit_text(code)
        return _checked(row, plan)
    _apply_loss(row, plan.cases, got)
    return _checked(row, plan)


def custom_cases(values: Sequence[str]) -> tuple[Case, ...]:
    return tuple((f"arg{index}", value) for index, value in enumerate(values))


def _validate_cases(cases: Sequence[Case]) -> None:
    if not 0 < len(cases) <= MAX_ARGS:
        raise ValueError(f"expected 1 to {MAX_ARGS} probe arguments, got {len(cases)}")
    if len({name for name, _ in cases}) != len(cases):
        raise ValueError("duplicate probe argument name")
    for name, value in cases:
        if "\0" in value:
            raise ValueError(f"probe argument {name} contains a NUL byte")
        if len(_encode(value)) > MAX_ARG_BYTES:
            raise ValueError(f"probe argument {name} exceeds {MAX_ARG_BYTES} bytes")


def build_report(
    seats: Sequence[Seat], python: str, cases: Sequence[Case] = CASES,
    timeout: float = DEFAULT_TIMEOUT, ops: Ops = REAL_OPS,
) -> dict[str, Any]:
    if not 0 < len(seats) <= MAX_SEATS:
        raise ValueError(f"expected 1 to {MAX_SEATS} seats, got {len(seats)}")
    if len({seat.launcher for seat in seats}) != len(seats):
        raise ValueError("duplicate seat launcher")
    if not python:
        raise ValueError("child interpreter must not be empty")
    _validate_cases(cases)
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    plan = Plan(python, tuple(cases), timeout)
    rows = [probe_seat(seat, plan, ops) for seat in seats]
    findings = sum(row["status"] != "ok" for row in rows)
    assert 0 <= findings <= len(rows) == len(seats)
    return {
        "schema": SCHEMA, "python": python, "timeout": timeout,
        "args": [{"name": name, "value": value} for name, value in plan.cases],
        "seats": rows, "finding_count": findings, "ok": findings == 0,
    }


def _show(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, (list, str)):
        return ascii(value)
    return str(value)


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Seat argv roundtrip: seats={len(report['seats'])} args={len(report['args'])} "
        f"findings={report['finding_count']} {verdict}"
    ]
    for row in report["seats"]:
        cause = "-" if row["cause"] is None else row["cause"]
        lines.append(
            f"{ascii(row['seat'])}: {row['status']} cause={cause} index={_show(row['index'])} "
            f"sent={_show(row['sent'])} received={_show(row['received'])} "
            f"received_count={_show(row['received_count'])} returncode={_show(row['returncode'])}"
        )
    return "\n".join(lines)


def _execute(args: argparse.Namespace, ops: Ops) -> int:
    seats = _select_seats(args.task_dir, args.project, args.vias or ())
    python = args.python
    if python is None:
        python = sys.executable if seats == [LOCAL_SEAT] else SEAT_PYTHON
    cases = CASES if args.values is None else custom_cases(args.values)
    report = build_report(seats, python, cases, args.timeout, ops)
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _fault_unquoted(value: str) -> tuple[list[str], str]:
    words = value.split()
    if not words:
        return [], "lost"
    if words != [value]:
        assert not set("*?[").intersection(value)
        return words, "split"
    matches = sorted(fnmatch.filter(DST_FILES, value)) if set("*?[").intersection(value) else []
    return (matches, "expanded") if matches else ([value], "ok")


def _fault_env(value: str) -> tuple[list[str], str]:
    return ([DST_HOME], "expanded") if value in ("~", "$HOME") else ([value], "ok")


def _fault_strip(value: str) -> tuple[list[str], str]:
    trimmed = value.strip()
    if trimmed == value:
        return [value], "ok"
    return [trimmed], ("split" if trimmed else "altered")


def _fault_dequote(value: str) -> tuple[list[str], str]:
    bare = value.translate({ord(char): None for char in "'\"\\"})
    return ([bare], "altered") if bare != value else ([value], "ok")


DST_ARG_FAULTS: dict[str, Callable[[str], tuple[list[str], str]]] = {
    "none": lambda value: ([value], "ok"), "unquoted": _fault_unquoted, "env": _fault_env,
    "strip": _fault_strip, "dequote": _fault_dequote,
}
DST_FAULTS = tuple(sorted((*DST_PROCESS, *DST_ARG_FAULTS, "drop_last", "append")))


def _dst_expected(fault: str, cases: Sequence[Case]) -> tuple[str, str | None, int | None]:
    if fault in DST_PROCESS:
        return (*DST_PROCESS[fault], None)
    if fault == "append":
        return "extra", "after_last", len(cases)
    if fault == "drop_last":
        return "lost", cases[-1][0], len(cases) - 1
    for index, (name, value) in enumerate(cases):
        status = DST_ARG_FAULTS[fault](value)[1]
        if status != "ok":
            return status, name, index
    return "ok", None, None


class _FakeWorld:
    def __init__(self, faults: Mapping[tuple[str, ...], str], seed: int) -> None:
        assert all(fault in DST_FAULTS for fault in faults.values())
        self.faults = dict(faults)
        self.rng = random.Random(seed)
        self.tokens: list[str] = []
        self.launches = 0
        self.ops = Ops(self.run, self.token)

    def token(self) -> str:
        value = f"{self.rng.getrandbits(64):016x}"
        self.tokens.append(value)
        return value

    def run(self, argv: Sequence[str], payload: bytes, timeout: float) -> tuple[int, bytes]:
        assert payload == CHILD_SOURCE and 0 < timeout <= MAX_TIMEOUT
        split = list(argv).index(SEAT_PYTHON)
        self.launches += 1
        fault = self.faults[tuple(argv[:split])]
        flags, marker, args = argv[split + 1 : split + 4], argv[split + 4], list(argv[split + 5 :])
        assert tuple(flags) == CHILD_FLAGS and marker == MARK_PREFIX + self.tokens[-1]
        if fault in DST_LAUNCH_ERRNO:
            number = DST_LAUNCH_ERRNO[fault]
            raise OSError(number, os.strerror(number), argv[0])
        if fault == "timeout":
            raise subprocess.TimeoutExpired(list(argv), timeout)
        return self._respond(fault, marker, args)

    def _respond(self, fault: str, marker: str, args: list[str]) -> tuple[int, bytes]:
        transform = DST_ARG_FAULTS.get(fault, DST_ARG_FAULTS["none"])
        got = [word for arg in args for word in transform(arg)[0]]
        got = got[:-1] if fault == "drop_last" else got + ["extra"] * (fault == "append")
        line = _report_line(marker, got)
        foreign = MARK_PREFIX + f"{int(self.tokens[-1], 16) ^ 1:016x}"
        outputs = {
            "silent": (127, b""),
            "flood": (0, b"x" * (MAX_OUTPUT + 1)),
            "foreign_marker": (0, _report_line(foreign, got) + b"\n"),
            "garbled": (0, line.replace(f" n={len(got)} ".encode(), f" n={len(got) + 1} ".encode()) + b"\n"),
            "crlf": (0, line + b"\r\n"),
            "banner": (0, b"Last login: never\n" + line + b"\n"),
        }
        return outputs.get(fault, (0, line + b"\n"))


def _dst_check(report: Mapping[str, Any], world: _FakeWorld, cases: Sequence[Case]) -> None:
    rows = report["seats"]
    assert [tuple(row["launcher"]) for row in rows] == list(world.faults)
    for row in rows:
        fault = world.faults[tuple(row["launcher"])]
        expected = _dst_expected(fault, cases)
        assert (row["status"], row["cause"], row["index"]) == expected, (fault, cases, row)
        if row["status"] == "split":
            assert row["received"] == row["sent"].split()
        if row["status"] == "extra":
            assert row["received"] == ["extra"] and row["received_count"] == len(cases) + 1
        if row["status"] == "expanded" and fault == "env":
            assert row["received"][0] == DST_HOME
    assert world.launches == len(rows) == len(set(world.tokens))
    failed = sum(row["status"] != "ok" for row in rows)
    assert report["finding_count"] == failed and report["ok"] == (failed == 0)


def _dst_seed(seed: int) -> tuple[set[str], set[str]]:
    rng = random.Random(seed)
    faults_seen: set[str] = set()
    statuses: set[str] = set()
    for step in range(DST_STEPS):
        cases = tuple(rng.sample(CASES, rng.randint(1, len(CASES))))
        faults: dict[tuple[str, ...], str] = {("seat-exec", f"seat-{index}"): rng.choice(DST_FAULTS) for index in range(rng.randint(1, 3))}
        seats = [Seat(launcher[1], launcher) for launcher in faults]
        renders = []
        for _ in range(2):
            world = _FakeWorld(faults, seed * 1_000 + step)
            report = build_report(seats, SEAT_PYTHON, cases, 1.0, world.ops)
            _dst_check(report, world, cases)
            renders.append(canon(report))
            statuses.update(row["status"] for row in report["seats"])
        assert renders[0] == renders[1]
        faults_seen.update(faults.values())
    return faults_seen, statuses


def _dst_real(scratch: Path) -> None:
    for name in DST_FILES:
        (scratch / name).write_text("", encoding="utf-8")
    ops = REAL_OPS._replace(run=lambda argv, payload, timeout: _run_process(argv, payload, timeout, scratch))
    vias = ("sh -c '\"$@\"' sh", DST_UNQUOTED, "sh -c '\"$@\" extra' sh", "sh -c 'exit 7' sh", "/nonexistent/seat-argv-launcher")
    rows = build_report([LOCAL_SEAT, *_via_seats(vias)], sys.executable, ops=ops)["seats"]
    observed = [(row["status"], row["cause"], row["index"]) for row in rows]
    assert observed == [
        ("ok", None, None), ("ok", None, None), ("lost", "empty", 0),
        ("extra", "after_last", len(CASES)), ("no_report", "exit:7", None), ("launch_failed", "ENOENT", None),
    ], observed
    assert rows[0]["received_count"] == rows[1]["received_count"] == len(CASES) and rows[3]["received"] == ["extra"]
    unquoted, evaluated = _via_seats((DST_UNQUOTED, "sh -c 'eval \"$@\"' sh"))
    checks = (
        (unquoted, ("seat arg", "x"), ("split", ["seat", "arg"])),
        (unquoted, ("plain", "*"), ("expanded", list(DST_FILES))),
        (unquoted, ("plain", " ", "x"), ("lost", [])),
        (evaluated, ("$0",), ("expanded", ["sh"])),
    )
    for seat, values, expected in checks:
        row = build_report([seat], sys.executable, custom_cases(values), ops=ops)["seats"][0]
        assert (row["status"], row["received"]) == expected, (values, row)
    hung = _via_seats(["sh -c 'exec sleep 5' sh"])
    row = build_report(hung, sys.executable, timeout=0.05)["seats"][0]
    assert (row["status"], row["cause"]) == DST_PROCESS["timeout"], row


def _dst_usage(task: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--via", "--arg", "--strict", "--json", "--out"))
    compose = ("--task-dir", str(task), "--project")
    invalid = (
        ("--timeout", "0"), ("--timeout", "nan"), ("--timeout", "61"), ("--timeout", "x"),
        ("--python", ""), ("--via", ""), ("--via", "sh -c 'open"), ("--via", "sh", "--via", "sh"),
        tuple(part for index in range(MAX_SEATS + 1) for part in ("--via", f"exec-{index}")),
        ("--arg", "a\0b"), ("--arg=" + "x" * (MAX_ARG_BYTES + 1),), ("--arg=x",) * (MAX_ARGS + 1),
        compose[:2], ("--project", "proj"), (*compose, "proj", "--via", "sh"),
        (*compose, "Not A Project"), ("--task-dir", str(task / "missing"), "--project", "proj"),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(())
    assert args.task_dir is None and args.project is None and args.vias is None and args.values is None
    assert args.python is None and args.out is None and not args.strict and not args.json
    assert args.timeout == DEFAULT_TIMEOUT


def _dst_cli(root: Path, task: Path) -> None:
    code, output, errors = _capture(lambda: main(("--json",)))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert report["ok"] and report["python"] == sys.executable and len(report["args"]) == len(CASES)
    target = root / "nested" / "probe.json"
    custom = ("--arg=", "--arg=--", "--arg= ", "--strict", "--json")
    code, output, errors = _capture(lambda: main((*custom, "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    written = target.read_text(encoding="utf-8")
    report = json.loads(written)
    assert written == canon(report) + "\n" and report["seats"][0]["received_count"] == 3
    assert report["args"] == [{"name": "arg0", "value": ""}, {"name": "arg1", "value": "--"}, {"name": "arg2", "value": " "}]
    lossy = ("--via", DST_UNQUOTED, "--python", sys.executable, "--arg", "seat arg")
    for flags, expected in (((), 0), (("--strict",), 1), (("--strict", "--json"), 1)):
        code, output, errors = _capture(lambda flags=flags: main((*lossy, *flags)))
        assert code == expected and errors == "", (flags, code, errors)
        assert "split" in output and "arg0" in output
        assert output.startswith("Seat argv roundtrip") != ("--json" in flags)
    seats = _compose_seats(task, "proj")
    assert [seat.name for seat in seats] == ["alpha", "beta"]
    assert all(seat.launcher[-3:] == ("exec", "-T", seat.name) for seat in seats)
    args = build_parser().parse_args(("--task-dir", str(task), "--project", "proj", "--strict"))
    world = _FakeWorld({seats[0].launcher: "none", seats[1].launcher: "unquoted"}, 99)
    code, output, errors = _capture(lambda: _execute(args, world.ops))
    assert code == 1 and errors == "" and world.launches == 2
    assert "'alpha': ok cause=- index=- " in output
    assert "'beta': lost cause=empty index=0 sent='' received=[] " in output


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    faults: set[str] = set()
    statuses: set[str] = set()
    for seed in DST_SEEDS:
        seen_faults, seen_statuses = _dst_seed(seed)
        faults.update(seen_faults)
        statuses.update(seen_statuses)
    assert faults == set(DST_FAULTS), sorted(set(DST_FAULTS) - faults)
    assert statuses == set(STATUSES), sorted(set(STATUSES) - statuses)
    with tempfile.TemporaryDirectory(prefix="rs-seat-argv-dst-", dir=root) as raw:
        scratch = Path(raw).absolute()
        real = scratch / "cwd"
        real.mkdir()
        _dst_real(real)
        task = scratch / "task"
        (task / "environment").mkdir(parents=True)
        (task / "task.toml").write_text("[agents.alpha]\n[agents.beta]\n", encoding="utf-8")
        (task / "environment" / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
        _dst_usage(task)
        _dst_cli(scratch, task)


if __name__ == "__main__":
    raise SystemExit(main())
