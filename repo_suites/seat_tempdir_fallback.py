from __future__ import annotations

import argparse
import errno
import json
import math
import os
import random
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
MAX_SEATS = 64
MAX_OUTPUT = 4096
MAX_TIMEOUT = 60.0
DEFAULT_TIMEOUT = 10.0
ENV_VARS = ("TMPDIR", "TEMP", "TMP")
FILE_PREFIX = "seat-tempdir-probe-"
STATUSES = ("inside", "fallback", "create_failed", "probe_failed")
STATES = ("writable", "missing", "not_dir", "unwritable", "unknown")
CAUSE_BY_STATE = {
    "writable": "env_ignored",
    "missing": "scratch_missing",
    "not_dir": "scratch_not_dir",
    "unwritable": "scratch_unwritable",
    "unknown": "scratch_unknown",
}
OUTCOMES = ("ok", "denied", "not_found", "os_error", "timeout", "nonzero_exit", "bad_output")
ERRNO_OUTCOMES = {errno.EACCES: "denied", errno.EPERM: "denied", errno.ENOENT: "not_found"}
CHILD_KEYS = frozenset({"tempdir", "name", "error", "removed"})
CHILD_SOURCE = (
    "import errno, json, os, sys, tempfile\n"
    "row = {'tempdir': None, 'name': None, 'error': None, 'removed': False}\n"
    "try:\n"
    "    row['tempdir'] = os.path.realpath(tempfile.gettempdir())\n"
    "    handle, path = tempfile.mkstemp(prefix=sys.argv[1])\n"
    "    os.close(handle)\n"
    "    row['name'] = os.path.basename(path)\n"
    "    os.unlink(path)\n"
    "    row['removed'] = True\n"
    "except OSError as exc:\n"
    "    row['error'] = errno.errorcode.get(exc.errno or 0, 'UNKNOWN')\n"
    "sys.stdout.write(json.dumps(row, sort_keys=True))\n"
)
DST_SEEDS = (3, 11, 97, 2026, 65537)
DST_STEPS = 16
DST_EXPECTED = {
    "none": ("inside", None, "ok", False),
    "missing": ("fallback", "scratch_missing", "ok", True),
    "not_dir": ("fallback", "scratch_not_dir", "ok", True),
    "unwritable": ("fallback", "scratch_unwritable", "ok", True),
    "unknown_state": ("fallback", "scratch_unknown", "ok", True),
    "env_ignored": ("fallback", "env_ignored", "ok", True),
    "no_usable": ("create_failed", None, "ok", True),
    "create_denied": ("create_failed", None, "ok", True),
    "unlink_denied": ("inside", None, "ok", True),
    "timeout": ("probe_failed", None, "timeout", True),
    "launch_missing": ("probe_failed", None, "not_found", True),
    "nonzero_exit": ("probe_failed", None, "nonzero_exit", True),
    "bad_json": ("probe_failed", None, "bad_output", True),
    "wrong_name": ("probe_failed", None, "bad_output", True),
    "relative_tempdir": ("probe_failed", None, "bad_output", True),
}
DST_FAULTS = tuple(sorted(DST_EXPECTED))

Runner = Callable[[Sequence[str], Mapping[str, str], Path, float], tuple[int, bytes]]


class Launch(TypedDict):
    outcome: str
    errno: str | None
    returncode: int | None


class Seat(TypedDict):
    scratch: str
    scratch_state: str
    status: str
    cause: str | None
    tempdir: str | None
    created: str | None
    removed: bool | None
    error: str | None
    launch: Launch


class Ops(NamedTuple):
    run: Runner
    inspect: Callable[[Path], str]
    token: Callable[[], str]


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 60]") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError("must be a finite number in (0, 60]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_tempdir_fallback",
        description=(
            "Start a fresh seat process with a configured scratch directory, create a disposable "
            "file through tempfile.mkstemp, and report when Python silently falls back outside it."
        ),
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error.",
    )
    parser.add_argument(
        "--scratch", action="append", type=Path, metavar="PATH",
        help="configured scratch directory (repeatable; default: value of --env-var)",
    )
    parser.add_argument(
        "--env-var", choices=ENV_VARS, default="TMPDIR",
        help="variable that carries the scratch directory into the seat (default: TMPDIR)",
    )
    parser.add_argument(
        "--python", default=sys.executable,
        help="absolute Python interpreter for the seat process (default: this interpreter)",
    )
    parser.add_argument("--cwd", type=Path, help="seat working directory (default: current directory)")
    parser.add_argument(
        "--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds per seat, in (0, 60]",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 when any seat has a finding")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _run_process(
    argv: Sequence[str], env: Mapping[str, str], cwd: Path, timeout: float
) -> tuple[int, bytes]:
    assert argv and math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    with tempfile.TemporaryFile() as sink:
        done = subprocess.run(
            list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=sink,
            stderr=subprocess.DEVNULL, timeout=timeout, check=False, start_new_session=True,
        )
        sink.seek(0)
        output = sink.read(MAX_OUTPUT + 1)
    return done.returncode, output


def _inspect_scratch(scratch: Path) -> str:
    try:
        mode = os.stat(scratch).st_mode
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unknown"
    if not stat.S_ISDIR(mode):
        return "not_dir"
    return "writable" if os.access(scratch, os.W_OK | os.X_OK) else "unwritable"


def _random_token() -> str:
    return os.urandom(8).hex()


REAL_OPS = Ops(_run_process, _inspect_scratch, _random_token)


def _errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "UNKNOWN")


def _launch(
    ops: Ops, argv: Sequence[str], env: Mapping[str, str], cwd: Path, timeout: float
) -> tuple[Launch, bytes]:
    try:
        code, output = ops.run(argv, env, cwd, timeout)
    except subprocess.TimeoutExpired:
        return {"outcome": "timeout", "errno": None, "returncode": None}, b""
    except OSError as exc:
        outcome = ERRNO_OUTCOMES.get(exc.errno or 0, "os_error")
        return {"outcome": outcome, "errno": _errno_name(exc), "returncode": None}, b""
    if code != 0:
        return {"outcome": "nonzero_exit", "errno": None, "returncode": code}, b""
    if len(output) > MAX_OUTPUT:
        return {"outcome": "bad_output", "errno": None, "returncode": code}, b""
    return {"outcome": "ok", "errno": None, "returncode": code}, output


def _parse_child(output: bytes, prefix: str) -> dict[str, Any] | None:
    assert prefix.startswith(FILE_PREFIX)
    try:
        row = json.loads(output.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(row, dict) or set(row) != CHILD_KEYS:
        return None
    tempdir, name, error, removed = row["tempdir"], row["name"], row["error"], row["removed"]
    typed = (
        (tempdir is None or (isinstance(tempdir, str) and os.path.isabs(tempdir)))
        and (name is None or (isinstance(name, str) and name.startswith(prefix) and "/" not in name))
        and (error is None or (isinstance(error, str) and 0 < len(error) <= 32))
        and isinstance(removed, bool)
    )
    if not typed:
        return None
    failed = name is None and error is not None and not removed
    created = name is not None and tempdir is not None and removed == (error is None)
    return row if failed or created else None


def _within(tempdir: str, scratch_real: str) -> bool:
    assert os.path.isabs(tempdir) and os.path.isabs(scratch_real)
    return os.path.commonpath((tempdir, scratch_real)) == scratch_real


def _checked(row: Seat) -> Seat:
    assert row["status"] in STATUSES and row["scratch_state"] in STATES
    assert row["launch"]["outcome"] in OUTCOMES
    assert (row["cause"] is not None) == (row["status"] == "fallback")
    assert row["cause"] is None or row["cause"] in CAUSE_BY_STATE.values()
    assert (row["launch"]["outcome"] == "ok") == (row["status"] != "probe_failed")
    if row["status"] == "probe_failed":
        assert row["tempdir"] is None and row["created"] is None and row["removed"] is None
    if row["status"] in ("inside", "fallback"):
        assert row["tempdir"] is not None and row["created"] is not None
        assert isinstance(row["removed"], bool) and row["removed"] == (row["error"] is None)
    if row["status"] == "create_failed":
        assert row["created"] is None and row["removed"] is False and row["error"] is not None
    return row


def _settle(row: Seat, child: Mapping[str, Any], scratch_real: str) -> None:
    tempdir, name = child["tempdir"], child["name"]
    row["tempdir"] = tempdir
    row["error"] = child["error"]
    row["removed"] = child["removed"]
    if name is None:
        row["status"] = "create_failed"
        return
    row["created"] = os.path.join(tempdir, name)
    if _within(tempdir, scratch_real):
        row["status"] = "inside"
        return
    row["status"] = "fallback"
    row["cause"] = CAUSE_BY_STATE[row["scratch_state"]]


def probe_seat(
    scratch: Path, python: str, env_var: str, cwd: Path, timeout: float, ops: Ops
) -> Seat:
    assert scratch.is_absolute() and os.path.isabs(python) and cwd.is_absolute()
    assert env_var in ENV_VARS and math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    token = ops.token()
    assert token.isascii() and token.isalnum() and 0 < len(token) <= 64
    prefix = f"{FILE_PREFIX}{token}-"
    state = ops.inspect(scratch)
    assert state in STATES
    env = {"PATH": os.defpath, "LC_ALL": "C", env_var: str(scratch)}
    argv = (python, "-I", "-S", "-c", CHILD_SOURCE, prefix)
    launch, output = _launch(ops, argv, env, cwd, timeout)
    row: Seat = {
        "scratch": str(scratch), "scratch_state": state, "status": "probe_failed",
        "cause": None, "tempdir": None, "created": None, "removed": None, "error": None,
        "launch": launch,
    }
    if launch["outcome"] != "ok":
        return _checked(row)
    child = _parse_child(output, prefix)
    if child is None:
        launch["outcome"] = "bad_output"
        return _checked(row)
    _settle(row, child, os.path.realpath(scratch))
    return _checked(row)


def _resolve_scratches(scratches: Sequence[Path]) -> list[Path]:
    if not 0 < len(scratches) <= MAX_SEATS:
        raise ValueError(f"expected 1 to {MAX_SEATS} scratch directories, got {len(scratches)}")
    resolved: list[Path] = []
    for scratch in scratches:
        absolute = scratch.absolute()
        if absolute in resolved:
            raise ValueError(f"duplicate scratch directory: {scratch}")
        resolved.append(absolute)
    assert len(resolved) == len(scratches)
    return resolved


def build_report(
    scratches: Sequence[Path], python: str, env_var: str, cwd: Path, timeout: float,
    ops: Ops = REAL_OPS,
) -> dict[str, Any]:
    if not os.path.isabs(python):
        raise ValueError(f"python must be an absolute path: {python}")
    if env_var not in ENV_VARS:
        raise ValueError(f"unknown env var: {env_var}")
    workdir = cwd.absolute()
    if not workdir.is_dir():
        raise ValueError(f"cwd is not a directory: {cwd}")
    seats = [
        probe_seat(scratch, python, env_var, workdir, timeout, ops)
        for scratch in _resolve_scratches(scratches)
    ]
    findings = sum(seat["status"] != "inside" or seat["removed"] is not True for seat in seats)
    assert 0 <= findings <= len(seats)
    return {
        "schema": SCHEMA, "python": python, "env_var": env_var, "cwd": str(workdir),
        "timeout": timeout, "seats": seats, "finding_count": findings, "ok": findings == 0,
    }


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Seat tempdir fallback: seats={len(report['seats'])} findings={report['finding_count']} "
        f"env_var={report['env_var']} {verdict}"
    ]
    for seat in report["seats"]:
        launch = seat["launch"]
        detail = launch["errno"] or launch["returncode"]
        lines.append(
            f"{ascii(seat['scratch'])}: {seat['status']} cause={seat['cause'] or '-'} "
            f"state={seat['scratch_state']} tempdir={ascii(seat['tempdir'] or '-')} "
            f"removed={seat['removed']} error={seat['error'] or '-'} "
            f"launch={launch['outcome']}({detail if detail is not None else '-'})"
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def _execute(args: argparse.Namespace, ops: Ops, environ: Mapping[str, str]) -> int:
    scratches = args.scratch
    if not scratches:
        configured = environ.get(args.env_var, "")
        if not configured:
            raise ValueError(f"no --scratch given and {args.env_var} is unset")
        scratches = [Path(configured)]
    cwd = args.cwd if args.cwd is not None else Path.cwd()
    report = build_report(scratches, args.python, args.env_var, cwd, args.timeout, ops)
    return _emit(args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS, os.environ)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


class _FakeWorld:
    def __init__(self, faults: Mapping[Path, str], seed: int, python: str) -> None:
        assert all(fault in DST_EXPECTED for fault in faults.values())
        self.faults = dict(faults)
        self.rng = random.Random(seed)
        self.python = python
        self.launches = 0

    def ops(self) -> Ops:
        return Ops(self.run, self.inspect, self.token)

    def token(self) -> str:
        return f"{self.rng.getrandbits(64):016x}"

    def inspect(self, scratch: Path) -> str:
        states = {
            "missing": "missing", "not_dir": "not_dir", "unwritable": "unwritable",
            "unknown_state": "unknown", "no_usable": "unwritable",
        }
        return states.get(self.faults[scratch], "writable")

    def run(
        self, argv: Sequence[str], env: Mapping[str, str], cwd: Path, timeout: float
    ) -> tuple[int, bytes]:
        assert argv[0] == self.python and argv[-1].startswith(FILE_PREFIX)
        assert cwd.is_absolute() and 0 < timeout <= MAX_TIMEOUT
        assert set(env) == {"PATH", "LC_ALL", *(name for name in ENV_VARS if name in env)}
        self.launches += 1
        scratch = next(Path(env[name]) for name in ENV_VARS if name in env)
        fault = self.faults[scratch]
        if fault == "timeout":
            raise subprocess.TimeoutExpired(list(argv), timeout)
        if fault == "launch_missing":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", argv[0])
        if fault == "nonzero_exit":
            return 1, b""
        if fault == "bad_json":
            return 0, b"{"
        return 0, json.dumps(self._child(scratch, fault, argv[-1]), sort_keys=True).encode()

    def _child(self, scratch: Path, fault: str, prefix: str) -> dict[str, Any]:
        inside = os.path.realpath(scratch)
        tempdir = {"relative_tempdir": "tmp"}.get(fault, inside)
        if fault in ("missing", "not_dir", "unwritable", "unknown_state", "env_ignored"):
            tempdir = "/tmp" if fault != "env_ignored" else "/var/tmp"
        name = ("other-" if fault == "wrong_name" else prefix) + f"{self.rng.getrandbits(32):08x}"
        if fault == "no_usable":
            return {"tempdir": None, "name": None, "error": "ENOENT", "removed": False}
        if fault == "create_denied":
            return {"tempdir": tempdir, "name": None, "error": "EACCES", "removed": False}
        if fault == "unlink_denied":
            return {"tempdir": tempdir, "name": name, "error": "EPERM", "removed": False}
        return {"tempdir": tempdir, "name": name, "error": None, "removed": True}


def _dst_check(report: Mapping[str, Any], world: _FakeWorld) -> None:
    seats = report["seats"]
    assert [Path(seat["scratch"]) for seat in seats] == list(world.faults)
    assert world.launches == len(seats)
    for seat in seats:
        fault = world.faults[Path(seat["scratch"])]
        status, cause, outcome, _ = DST_EXPECTED[fault]
        assert (seat["status"], seat["cause"], seat["launch"]["outcome"]) == (
            status, cause, outcome
        ), (fault, seat)
        if seat["created"] is not None:
            assert seat["created"].startswith(seat["tempdir"] + "/")
    findings = sum(DST_EXPECTED[fault][3] for fault in world.faults.values())
    assert report["finding_count"] == findings and report["ok"] == (findings == 0)


def _dst_seed(root: Path, seed: int) -> set[str]:
    rng = random.Random(seed)
    seen: set[str] = set()
    root.mkdir(parents=True, exist_ok=True)
    for step in range(DST_STEPS):
        base = root / f"seed-{seed}" / f"step-{step}"
        faults = {base / f"seat-{index}": rng.choice(DST_FAULTS) for index in range(rng.randint(1, 4))}
        env_var = rng.choice(ENV_VARS)
        renders = []
        for _ in range(2):
            world = _FakeWorld(faults, seed * 1_000 + step, sys.executable)
            report = build_report(list(faults), sys.executable, env_var, root, 1.0, world.ops())
            _dst_check(report, world)
            renders.append(canon(report))
        assert renders[0] == renders[1]
        seen.update(faults.values())
    return seen


def _dst_real(root: Path) -> None:
    scratch = root / "real"
    scratch.mkdir()
    blocker = root / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")
    missing = root / "missing"
    report = build_report((scratch, missing, blocker), sys.executable, "TMPDIR", root, DEFAULT_TIMEOUT)
    inside, absent, blocked = report["seats"]
    assert inside["status"] == "inside" and inside["removed"] is True, inside
    assert inside["tempdir"] == os.path.realpath(scratch) and not any(scratch.iterdir())
    assert absent["status"] == "fallback" and absent["cause"] == "scratch_missing", absent
    assert blocked["status"] == "fallback" and blocked["cause"] == "scratch_not_dir", blocked
    for seat in (absent, blocked):
        assert seat["removed"] is True and not _within(seat["tempdir"], os.path.realpath(seat["scratch"]))
    assert not missing.exists() and report["finding_count"] == 2 and not report["ok"]


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_usage(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--scratch" in output and "--strict" in output and errors == ""
    real = str(root / "real")
    invalid = (
        ("--timeout", "0"), ("--timeout", "nan"), ("--timeout", "61"), ("--timeout", "x"),
        ("--scratch", real, "--python", "python3"), ("--scratch", real, "--env-var", "HOME"),
        ("--scratch", real, "--scratch", real), ("--scratch", real, "--cwd", str(root / "nope")),
        tuple(["--scratch", real] * (MAX_SEATS + 1)),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(())
    assert args.scratch is None and args.out is None and args.cwd is None
    assert not args.strict and not args.json and args.env_var == "TMPDIR"
    assert args.python == sys.executable and args.timeout == DEFAULT_TIMEOUT
    try:
        _execute(args, REAL_OPS, {})
    except ValueError as exc:
        assert "TMPDIR is unset" in str(exc)
    else:
        raise AssertionError("missing scratch configuration must fail")


def _dst_cli(root: Path) -> None:
    real = str(root / "real")
    base = ("--scratch", real, "--cwd", str(root))
    code, output, errors = _capture(lambda: main((*base, "--json", "--strict", "--env-var", "TMP")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    target = root / "nested" / "report.json"
    code, output, errors = _capture(lambda: main((*base, "--json", "--out", str(target))))
    written = target.read_text(encoding="utf-8")
    assert code == 0 and output == "" and errors == "" and written == canon(json.loads(written)) + "\n"
    args = build_parser().parse_args(("--cwd", str(root), "--strict"))
    code, output, errors = _capture(lambda: _execute(args, REAL_OPS, {"TMPDIR": real}))
    assert code == 0 and errors == "" and output.startswith("Seat tempdir fallback") and "PASS" in output
    missing = str(root / "missing")
    for flags, expected in (((), 0), (("--strict",), 1), (("--strict", "--json"), 1)):
        args = build_parser().parse_args(("--scratch", missing, "--cwd", str(root), *flags))
        world = _FakeWorld({Path(missing): "missing"}, 99, sys.executable)
        code, output, errors = _capture(lambda args=args, world=world: _execute(args, world.ops(), {}))
        assert code == expected and errors == "" and "scratch_missing" in output
        assert "fallback" in output and world.launches == 1


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-seat-tempdir-dst-", dir=root) as raw:
        scratch = Path(raw).absolute()
        seen: set[str] = set()
        for seed in DST_SEEDS:
            seen.update(_dst_seed(scratch / "sim", seed))
        assert seen == set(DST_FAULTS), sorted(set(DST_FAULTS) - seen)
        _dst_real(scratch)
        _dst_usage(scratch)
        _dst_cli(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
