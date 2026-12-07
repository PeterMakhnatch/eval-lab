from __future__ import annotations

import argparse
import errno
import json
import math
import os
import random
import stat
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from .rt_common import canon

SCHEMA = 1
MAX_DIRS = 64
MAX_OUTPUT = 4096
MAX_TIMEOUT = 60.0
DEFAULT_TIMEOUT = 5.0
DEFAULT_INTERPRETER = "/bin/sh"
SCRIPT_PREFIX = ".workdir-exec-probe-"
STATUSES = (
    "ok", "create_denied", "direct_exec_denied", "direct_exec_failed", "interpreter_failed",
)
CAUSES = ("noexec_mount", "mode_bits_dropped", "exec_policy_denied")
OUTCOMES = (
    "ok", "denied", "exec_format", "not_found", "os_error", "timeout", "nonzero_exit",
    "wrong_output",
)
ERRNO_OUTCOMES = {
    errno.EACCES: "denied",
    errno.EPERM: "denied",
    errno.ENOEXEC: "exec_format",
    errno.ENOENT: "not_found",
}
DST_SEEDS = (1, 7, 42, 2024, 31337)
DST_STEPS = 24
DST_EXPECTED = {
    "none": ("ok", None),
    "noexec_mount": ("direct_exec_denied", "noexec_mount"),
    "mode_dropped": ("direct_exec_denied", "mode_bits_dropped"),
    "policy_denied": ("direct_exec_denied", "exec_policy_denied"),
    "create_denied": ("create_denied", None),
    "chmod_denied": ("create_denied", None),
    "exec_format": ("direct_exec_failed", None),
    "direct_timeout": ("direct_exec_failed", None),
    "wrong_output": ("direct_exec_failed", None),
    "interpreter_missing": ("interpreter_failed", None),
    "nonzero_exit": ("interpreter_failed", None),
    "cleanup_denied": ("ok", None),
}
DST_FAULTS = tuple(sorted(DST_EXPECTED))

Runner = Callable[[Sequence[str], Path, float], tuple[int, bytes]]


class Launch(TypedDict):
    outcome: str
    errno: str | None
    returncode: int | None


class Probe(TypedDict):
    dir: str
    status: str
    cause: str | None
    mount_noexec: bool | None
    exec_bit: bool | None
    create_error: str | None
    direct: Launch | None
    interpreter: Launch | None
    cleaned: bool


class Ops(NamedTuple):
    write: Callable[[Path, bytes], None]
    chmod: Callable[[Path, int], None]
    run: Runner
    remove: Callable[[Path], None]
    noexec: Callable[[Path], bool | None]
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
        prog="python -m repo_suites.workdir_exec_probe",
        description=(
            "Create a disposable script in each work directory and compare a direct launch "
            "with an interpreter launch of the same script."
        ),
        epilog="Exit codes: 0 report written, 1 findings with --strict, 2 usage or probe error.",
    )
    parser.add_argument(
        "--dir", dest="dirs", action="append", type=Path, metavar="PATH",
        help="work directory to probe (repeatable; default: current directory)",
    )
    parser.add_argument(
        "--interpreter", default=DEFAULT_INTERPRETER,
        help=f"absolute interpreter path for the comparison launch (default: {DEFAULT_INTERPRETER})",
    )
    parser.add_argument(
        "--timeout", type=_timeout, default=DEFAULT_TIMEOUT, help="seconds per launch, in (0, 60]",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 when any directory fails")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _write_script(path: Path, body: bytes) -> None:
    assert path.is_absolute() and body.startswith(b"#!")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o700)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(body)


def _run_process(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
    assert argv and math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    environment = {"PATH": os.defpath, "LC_ALL": "C"}
    with tempfile.TemporaryFile() as sink:
        done = subprocess.run(
            list(argv), cwd=cwd, env=environment, stdin=subprocess.DEVNULL, stdout=sink,
            stderr=subprocess.DEVNULL, timeout=timeout, check=False, start_new_session=True,
        )
        sink.seek(0)
        output = sink.read(MAX_OUTPUT + 1)
    return done.returncode, output


def _remove_script(path: Path) -> None:
    path.unlink(missing_ok=True)


def _mount_noexec(directory: Path) -> bool | None:
    flag = getattr(os, "ST_NOEXEC", 0)
    if not flag:
        return None
    try:
        return bool(os.statvfs(directory).f_flag & flag)
    except OSError:
        return None


def _random_token() -> str:
    return os.urandom(8).hex()


REAL_OPS = Ops(_write_script, os.chmod, _run_process, _remove_script, _mount_noexec, _random_token)


def _errno_name(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "UNKNOWN")


def _launch(ops: Ops, argv: Sequence[str], cwd: Path, timeout: float, token: str) -> Launch:
    assert 1 <= len(argv) <= 2
    try:
        code, output = ops.run(argv, cwd, timeout)
    except subprocess.TimeoutExpired:
        return {"outcome": "timeout", "errno": None, "returncode": None}
    except OSError as exc:
        outcome = ERRNO_OUTCOMES.get(exc.errno or 0, "os_error")
        return {"outcome": outcome, "errno": _errno_name(exc), "returncode": None}
    assert len(output) <= MAX_OUTPUT + 1
    if code != 0:
        return {"outcome": "nonzero_exit", "errno": None, "returncode": code}
    outcome = "ok" if output == f"{token}\n".encode("ascii") else "wrong_output"
    return {"outcome": outcome, "errno": None, "returncode": code}


def _classify(
    direct: Launch, interpreted: Launch, noexec: bool | None, exec_bit: bool
) -> tuple[str, str | None]:
    assert direct["outcome"] in OUTCOMES and interpreted["outcome"] in OUTCOMES
    if interpreted["outcome"] != "ok":
        return "interpreter_failed", None
    if direct["outcome"] == "ok":
        return "ok", None
    if direct["outcome"] != "denied":
        return "direct_exec_failed", None
    if noexec:
        return "direct_exec_denied", "noexec_mount"
    if not exec_bit:
        return "direct_exec_denied", "mode_bits_dropped"
    return "direct_exec_denied", "exec_policy_denied"


def _checked(row: Probe) -> Probe:
    assert row["status"] in STATUSES
    assert (row["cause"] is not None) == (row["status"] == "direct_exec_denied")
    assert row["cause"] is None or row["cause"] in CAUSES
    launched = row["direct"] is not None
    assert launched == (row["interpreter"] is not None) == (row["exec_bit"] is not None)
    assert launched == (row["status"] != "create_denied") == (row["create_error"] is None)
    return row


def _launch_both(
    row: Probe, ops: Ops, script: Path, interpreter: str, timeout: float, token: str
) -> None:
    try:
        ops.chmod(script, 0o700)
        mode = script.stat().st_mode
    except OSError as exc:
        row["create_error"] = _errno_name(exc)
        return
    exec_bit = bool(mode & stat.S_IXUSR)
    direct = _launch(ops, (str(script),), script.parent, timeout, token)
    interpreted = _launch(ops, (interpreter, str(script)), script.parent, timeout, token)
    status, cause = _classify(direct, interpreted, row["mount_noexec"], exec_bit)
    row["status"] = status
    row["cause"] = cause
    row["exec_bit"] = exec_bit
    row["direct"] = direct
    row["interpreter"] = interpreted


def _cleaned(ops: Ops, script: Path) -> bool:
    try:
        ops.remove(script)
    except OSError:
        return False
    return True


def probe_dir(directory: Path, interpreter: str, timeout: float, ops: Ops) -> Probe:
    assert directory.is_absolute() and os.path.isabs(interpreter)
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    token = ops.token()
    assert token.isascii() and token.isalnum() and 0 < len(token) <= 64
    script = directory / f"{SCRIPT_PREFIX}{token}.sh"
    body = f"#!{interpreter}\nprintf '%s\\n' {token}\n".encode()
    row: Probe = {
        "dir": str(directory), "status": "create_denied", "cause": None,
        "mount_noexec": ops.noexec(directory), "exec_bit": None, "create_error": None,
        "direct": None, "interpreter": None, "cleaned": True,
    }
    try:
        ops.write(script, body)
    except OSError as exc:
        row["create_error"] = _errno_name(exc)
        row["cleaned"] = _cleaned(ops, script)
        return _checked(row)
    try:
        _launch_both(row, ops, script, interpreter, timeout, token)
    finally:
        row["cleaned"] = _cleaned(ops, script)
    return _checked(row)


def _resolve_dirs(dirs: Sequence[Path]) -> list[Path]:
    if not 0 < len(dirs) <= MAX_DIRS:
        raise ValueError(f"expected 1 to {MAX_DIRS} directories, got {len(dirs)}")
    resolved: list[Path] = []
    for directory in dirs:
        absolute = directory.absolute()
        if not absolute.is_dir():
            raise ValueError(f"not a directory: {directory}")
        if absolute in resolved:
            raise ValueError(f"duplicate directory: {directory}")
        resolved.append(absolute)
    assert len(resolved) == len(dirs)
    return resolved


def build_report(
    dirs: Sequence[Path], interpreter: str, timeout: float, ops: Ops = REAL_OPS
) -> dict[str, Any]:
    if not os.path.isabs(interpreter):
        raise ValueError(f"interpreter must be an absolute path: {interpreter}")
    rows = [probe_dir(directory, interpreter, timeout, ops) for directory in _resolve_dirs(dirs)]
    findings = sum(row["status"] != "ok" or not row["cleaned"] for row in rows)
    assert 0 <= findings <= len(rows)
    return {
        "schema": SCHEMA,
        "interpreter": interpreter,
        "timeout": timeout,
        "dirs": rows,
        "finding_count": findings,
        "ok": findings == 0,
    }


def _launch_text(launch: Launch | None) -> str:
    if launch is None:
        return "-"
    detail = launch["errno"] or launch["returncode"]
    return launch["outcome"] if detail is None else f"{launch['outcome']}({detail})"


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Workdir exec probe: dirs={len(report['dirs'])} findings={report['finding_count']} "
        f"interpreter={report['interpreter']} {verdict}"
    ]
    for row in report["dirs"]:
        lines.append(
            f"{ascii(row['dir'])}: {row['status']} cause={row['cause'] or '-'} "
            f"direct={_launch_text(row['direct'])} "
            f"interpreter={_launch_text(row['interpreter'])} "
            f"mount_noexec={row['mount_noexec']} exec_bit={row['exec_bit']} "
            f"create_error={row['create_error'] or '-'} cleaned={row['cleaned']}"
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


def _execute(args: argparse.Namespace, ops: Ops) -> int:
    dirs = args.dirs or [Path.cwd()]
    report = build_report(dirs, args.interpreter, args.timeout, ops)
    return _emit(args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


class _FakeWorld:
    def __init__(self, faults: Mapping[Path, str], seed: int) -> None:
        assert all(fault in DST_EXPECTED for fault in faults.values())
        self.faults = dict(faults)
        self.rng = random.Random(seed)
        self.tokens: list[str] = []
        self.launches = 0

    def ops(self) -> Ops:
        return Ops(self.write, self.chmod, self.run, self.remove, self.noexec, self.token)

    def token(self) -> str:
        value = f"{self.rng.getrandbits(64):016x}"
        self.tokens.append(value)
        return value

    def noexec(self, directory: Path) -> bool:
        return self.faults[directory] == "noexec_mount"

    def write(self, path: Path, body: bytes) -> None:
        if self.faults[path.parent] == "create_denied":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        _write_script(path, body)

    def chmod(self, path: Path, mode: int) -> None:
        fault = self.faults[path.parent]
        if fault == "chmod_denied":
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        os.chmod(path, 0o600 if fault == "mode_dropped" else mode)

    def remove(self, path: Path) -> None:
        if self.faults[path.parent] == "cleanup_denied":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        path.unlink(missing_ok=True)

    def run(self, argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int, bytes]:
        assert 1 <= len(argv) <= 2 and timeout > 0
        self.launches += 1
        script = Path(argv[-1])
        assert script.parent == cwd and self.tokens[-1].encode() in script.read_bytes()
        fault = self.faults[cwd]
        if len(argv) == 1:
            return self._direct(argv, script, fault, timeout)
        if fault == "interpreter_missing":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", argv[0])
        if fault == "nonzero_exit":
            return 127, b""
        return 0, f"{self.tokens[-1]}\n".encode()

    def _direct(
        self, argv: Sequence[str], script: Path, fault: str, timeout: float
    ) -> tuple[int, bytes]:
        executable = bool(script.stat().st_mode & stat.S_IXUSR)
        if fault in ("noexec_mount", "policy_denied") or not executable:
            raise PermissionError(errno.EACCES, "Permission denied", str(script))
        if fault == "exec_format":
            raise OSError(errno.ENOEXEC, "Exec format error", str(script))
        if fault == "direct_timeout":
            raise subprocess.TimeoutExpired(list(argv), timeout)
        if fault == "wrong_output":
            return 0, b"unexpected\n"
        return 0, f"{self.tokens[-1]}\n".encode()


def _dst_check(report: Mapping[str, Any], world: _FakeWorld) -> None:
    rows = report["dirs"]
    assert [Path(row["dir"]) for row in rows] == list(world.faults)
    launched = 0
    for row in rows:
        directory = Path(row["dir"])
        fault = world.faults[directory]
        assert (row["status"], row["cause"]) == DST_EXPECTED[fault], (fault, row)
        assert row["cleaned"] == (fault != "cleanup_denied")
        leftovers = sorted(directory.iterdir())
        assert len(leftovers) == int(fault == "cleanup_denied"), leftovers
        for leftover in leftovers:
            assert leftover.name.startswith(SCRIPT_PREFIX)
            leftover.unlink()
        launched += 2 * int(row["direct"] is not None)
    assert world.launches == launched
    failed = sum(DST_EXPECTED[fault][0] != "ok" or fault == "cleanup_denied"
                 for fault in world.faults.values())
    assert report["finding_count"] == failed and report["ok"] == (failed == 0)


def _dst_seed(root: Path, seed: int) -> set[str]:
    rng = random.Random(seed)
    seen: set[str] = set()
    for step in range(DST_STEPS):
        base = root / f"seed-{seed}" / f"step-{step}"
        faults: dict[Path, str] = {}
        for index in range(rng.randint(1, 3)):
            directory = base / f"dir-{index}"
            directory.mkdir(parents=True)
            faults[directory] = rng.choice(DST_FAULTS)
        renders = []
        for _ in range(2):
            world = _FakeWorld(faults, seed * 1_000 + step)
            report = build_report(list(faults), DEFAULT_INTERPRETER, 1.0, world.ops())
            _dst_check(report, world)
            renders.append(canon(report))
        assert renders[0] == renders[1]
        seen.update(faults.values())
    return seen


def _dst_real(root: Path) -> None:
    directory = root / "real"
    directory.mkdir()
    report = build_report((directory,), DEFAULT_INTERPRETER, DEFAULT_TIMEOUT)
    row = report["dirs"][0]
    assert row["interpreter"] == {"outcome": "ok", "errno": None, "returncode": 0}, row
    assert row["status"] in ("ok", "direct_exec_denied") and row["exec_bit"] is True
    assert row["status"] == "ok" or row["cause"] in ("noexec_mount", "exec_policy_denied")
    assert not row["mount_noexec"] or row["status"] == "direct_exec_denied"
    assert row["cleaned"] and not any(directory.iterdir())
    dropped = REAL_OPS._replace(chmod=lambda path, _mode: os.chmod(path, 0o600))
    row = build_report((directory,), DEFAULT_INTERPRETER, DEFAULT_TIMEOUT, dropped)["dirs"][0]
    assert row["status"] == "direct_exec_denied" and row["exec_bit"] is False, row
    assert row["cause"] in ("noexec_mount", "mode_bits_dropped")
    assert row["direct"] is not None and row["direct"]["errno"] == "EACCES"
    assert row["cleaned"] and not any(directory.iterdir())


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
    assert code == 0 and "--interpreter" in output and "--strict" in output and errors == ""
    real = str(root / "real")
    invalid = (
        ("--timeout", "0"), ("--timeout", "nan"), ("--timeout", "61"), ("--timeout", "x"),
        ("--dir", real, "--interpreter", "sh"), ("--dir", str(root / "missing")),
        ("--dir", real, "--dir", real), tuple(["--dir", real] * (MAX_DIRS + 1)),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(())
    assert args.dirs is None and args.out is None and not args.strict and not args.json
    assert args.interpreter == DEFAULT_INTERPRETER and args.timeout == DEFAULT_TIMEOUT


def _dst_cli(root: Path) -> None:
    real = str(root / "real")
    code, output, errors = _capture(lambda: main(("--dir", real, "--json")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    target = root / "nested" / "probe.json"
    code, output, errors = _capture(lambda: main(("--dir", real, "--json", "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    written = target.read_text(encoding="utf-8")
    assert written == canon(json.loads(written)) + "\n"
    code, output, errors = _capture(lambda: main(("--dir", real, "--strict")))
    assert code == int(not report["ok"]) and errors == "" and output.startswith("Workdir")
    denied = root / "denied"
    denied.mkdir()
    for flags, expected in (((), 0), (("--strict",), 1), (("--strict", "--json"), 1)):
        args = build_parser().parse_args(("--dir", str(denied), *flags))
        world = _FakeWorld({denied: "policy_denied"}, 99)
        code, output, errors = _capture(lambda args=args, world=world: _execute(args, world.ops()))
        assert code == expected and errors == "" and "direct_exec_denied" in output
        assert "exec_policy_denied" in output and not any(denied.iterdir())


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-workdir-exec-dst-", dir=root) as raw:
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
