from __future__ import annotations

import argparse
import errno
import json
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon, sha256_text

SCHEMA = 1
DEFAULT_PSQL = "psql -X"
DEFAULT_TIMEOUT = 30.0
MIN_TIMEOUT = 0.05
MAX_TIMEOUT = 600.0
MAX_ARGS = 64
MAX_OUTPUT = 8192
MAX_DETAIL = 200
WORK_PREFIX = ".psql-batch-error-probe-"
BATCH_FILE = "batch.sql"
DELIVERIES = ("stdin", "file")
SQLSTATE = "22012"
ERROR_TEXT = "division by zero"
MARKER = "psql-batch-error-probe-marker"
CONNECT_EXIT = 2
BATCH = (
    "\\set VERBOSITY verbose\n"
    "SELECT 1 / 0 AS psql_batch_error_probe_divide;\n"
    "SELECT 'psql-batch-' || 'error-probe-marker' AS psql_batch_error_probe_marker;\n"
)
INPUT_FLAGS = ("-c", "-f", "--command", "--file")
STATUSES = ("ok", "error_masked", "error_not_observed", "connection_failed", "timeout", "launch_failed")
HINT = "set -v ON_ERROR_STOP=1 on the verifier's psql command so a failed statement fails the batch"
URI_SECRET = re.compile(r"(postgres(?:ql)?://[^:/@\s]*:)[^@\s]*@", re.IGNORECASE)
KEY_SECRET = re.compile(r"(password\s*=\s*)('[^']*'|[^\s']+)", re.IGNORECASE)

Runner = Callable[[Sequence[str], bytes, float], tuple[int | None, bytes, bytes]]


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]") from exc
    if not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"must be a number in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.psql_batch_error_probe",
        description="Run the configured psql verifier command on a read-only batch that divides by "
        "zero before a valid SELECT, and flag a successful exit after the failed statement.",
        epilog="Statuses: ok, error_masked, error_not_observed, connection_failed, timeout, "
        "launch_failed. Exit codes: 0 report written, 1 status not ok with --strict, 2 usage error.",
    )
    parser.add_argument("--psql", default=DEFAULT_PSQL, metavar="CMD",
                        help=f"verifier psql command with its connection options, without -c or -f "
                        f"(default: {DEFAULT_PSQL!r})")
    parser.add_argument("--delivery", choices=DELIVERIES, default="stdin",
                        help="send the batch on standard input or through -f FILE (default: stdin)")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help=f"limit for the psql run, in [{MIN_TIMEOUT}, {MAX_TIMEOUT}] "
                        f"(default: {DEFAULT_TIMEOUT})")
    parser.add_argument("--work", type=Path, default=Path(tempfile.gettempdir()), metavar="DIR",
                        help="existing directory for the disposable batch file (default: system temp)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when the status is not ok")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _run_real(argv: Sequence[str], payload: bytes, timeout: float) -> tuple[int | None, bytes, bytes]:
    try:
        done = subprocess.run(list(argv), input=payload, capture_output=True, timeout=timeout,
                              check=False, start_new_session=True)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, bytes) else b""
        err = exc.stderr if isinstance(exc.stderr, bytes) else b""
        return None, out[-MAX_OUTPUT:], err[-MAX_OUTPUT:]
    return done.returncode, done.stdout[-MAX_OUTPUT:], done.stderr[-MAX_OUTPUT:]


def redact(text: str) -> str:
    return KEY_SECRET.sub(r"\1***", URI_SECRET.sub(r"\1***@", text))


def _assert_batch() -> None:
    statements = [line for line in BATCH.splitlines() if not line.startswith("\\")]
    assert len(statements) == 2
    assert all(line.startswith("SELECT ") and line.endswith(";") for line in statements)
    assert "1 / 0" in statements[0] and "psql_batch_error_probe_marker" in statements[1]
    assert MARKER not in BATCH and SQLSTATE not in BATCH and ERROR_TEXT not in BATCH.lower()


def psql_argv(command: str) -> list[str]:
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise ValueError(f"cannot parse --psql: {exc}") from exc
    if not argv:
        raise ValueError("--psql must name a command")
    if len(argv) > MAX_ARGS:
        raise ValueError(f"--psql has more than {MAX_ARGS} arguments")
    for arg in argv[1:]:
        named = arg.split("=", 1)[0] if arg.startswith("--") else arg[:2]
        if named in INPUT_FLAGS:
            raise ValueError(f"--psql must not supply its own input: {redact(arg)}")
    return argv


def _detail(stdout: str, stderr: str) -> str:
    lines = [line.strip() for line in (stderr or stdout).splitlines() if line.strip()]
    return ascii(redact(lines[-1]))[1:-1][:MAX_DETAIL] if lines else ""


def classify(code: int | None, stdout: str, stderr: str) -> tuple[str, str | None]:
    text = stdout + "\n" + stderr
    if code is None:
        return "timeout", None
    if SQLSTATE not in text and ERROR_TEXT not in text.lower():
        if code == CONNECT_EXIT:
            return "connection_failed", None
        return "error_not_observed", f"exit_{code}"
    if code == 0:
        return "error_masked", "continued" if MARKER in stdout else "stopped"
    return "ok", None


def _execute(argv: Sequence[str], delivery: str, base: Path, timeout: float,
             runner: Runner) -> tuple[int | None, str, str, str | None]:
    assert delivery in DELIVERIES and base.is_dir()
    payload = BATCH.encode("utf-8")
    command = list(argv)
    if delivery == "file":
        batch = base / BATCH_FILE
        batch.write_bytes(payload)
        command.extend(("-f", str(batch)))
        payload = b""
    try:
        code, out, err = runner(command, payload, timeout)
    except OSError as exc:
        name = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
        return None, "", "", name
    assert code is None or isinstance(code, int)
    batch_path = str(base / BATCH_FILE)
    text_out = out[-MAX_OUTPUT:].decode("utf-8", "replace").replace(batch_path, BATCH_FILE)
    text_err = err[-MAX_OUTPUT:].decode("utf-8", "replace").replace(batch_path, BATCH_FILE)
    return code, text_out, text_err, None


def build_report(command: str, delivery: str, timeout: float, work: Path,
                 runner: Runner = _run_real) -> dict[str, Any]:
    if not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]: {timeout}")
    if delivery not in DELIVERIES:
        raise ValueError(f"unknown delivery: {delivery}")
    if not work.is_dir():
        raise ValueError(f"work directory does not exist: {work}")
    _assert_batch()
    argv = psql_argv(command)
    base = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=work))
    try:
        code, out, err, launch = _execute(argv, delivery, base, timeout, runner)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    status, cause = ("launch_failed", launch) if launch is not None else classify(code, out, err)
    assert status in STATUSES
    text = out + "\n" + err
    return {
        "schema": SCHEMA, "psql": [redact(arg) for arg in argv], "delivery": delivery,
        "timeout_seconds": timeout, "batch_sha256": sha256_text(BATCH), "exit": code,
        "error_observed": SQLSTATE in text or ERROR_TEXT in text.lower(),
        "marker_seen": MARKER in out, "status": status, "cause": cause,
        "detail": launch or _detail(out, err), "cleaned": not base.exists(), "ok": status == "ok",
    }


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"psql batch error probe: status={report['status']} cause={report['cause'] or '-'} "
        f"exit={report['exit']} {verdict}",
        f"psql={ascii(shlex.join(report['psql']))} delivery={report['delivery']} "
        f"error_observed={report['error_observed']} marker_seen={report['marker_seen']} "
        f"cleaned={report['cleaned']}",
        f"detail={report['detail'] or '-'}",
    ]
    if report["status"] == "error_masked":
        lines.append(f"hint: {HINT}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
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
        return _emit(args, build_report(args.psql, args.delivery, args.timeout, args.work))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


DST_SEEDS = (3, 41, 977, 2026, 65537)
DST_EXPECTED: dict[tuple[str, bool], tuple[str, str | None]] = {
    ("none", True): ("ok", None), ("none", False): ("error_masked", "continued"),
    ("localized", True): ("ok", None), ("localized", False): ("error_masked", "continued"),
    ("echo", True): ("ok", None), ("echo", False): ("error_masked", "continued"),
    ("or_true", True): ("error_masked", "stopped"), ("or_true", False): ("error_masked", "continued"),
    ("swallow", True): ("error_not_observed", "exit_3"), ("swallow", False): ("error_not_observed", "exit_0"),
    ("refused", True): ("connection_failed", None), ("refused", False): ("connection_failed", None),
    ("hang", True): ("timeout", None), ("hang", False): ("timeout", None),
    ("missing", True): ("launch_failed", "ENOENT"), ("denied", False): ("launch_failed", "EACCES"),
}
DST_CASES = tuple(sorted(DST_EXPECTED))
DST_STOP_FLAGS = (("-v", "ON_ERROR_STOP=1"), ("--set=ON_ERROR_STOP=on",), ("-vON_ERROR_STOP=true",),
                  ("--variable", "ON_ERROR_STOP=yes"))
DST_PASSWORD = "s3cr3t-dst-pw"
FAKE_PSQL = (
    "import sys\n"
    "args = sys.argv[1:]\n"
    "stop = any(arg.endswith('ON_ERROR_STOP=1') for arg in args)\n"
    "source = open(args[args.index('-f') + 1]).read() if '-f' in args else sys.stdin.read()\n"
    "for line in source.splitlines():\n"
    "    if '1 / 0' in line:\n"
    "        sys.stderr.write('ERROR:  22012: division by zero\\n')\n"
    "        if stop:\n"
    "            sys.exit(3)\n"
    "    elif line.startswith('SELECT'):\n"
    "        print('psql-batch-' + 'error-probe-marker')\n"
)


def _fake_stops(argv: Sequence[str]) -> bool:
    assert len(argv) <= MAX_ARGS + 2
    values = [value for flag, value in zip(argv, argv[1:], strict=False) if flag in ("-v", "--set", "--variable")]
    values.extend(arg.split("=", 1)[1] for arg in argv if arg.startswith(("--set=", "--variable=")))
    values.extend(arg[2:] for arg in argv if arg.startswith("-v") and len(arg) > 2)
    return any(value.split("=", 1)[0] == "ON_ERROR_STOP"
               and value.split("=", 1)[-1].lower() in ("1", "on", "true", "yes") for value in values)


def _fake_source(argv: Sequence[str], payload: bytes) -> tuple[str, str]:
    if "-f" not in argv:
        return "<stdin>", payload.decode("utf-8")
    assert not payload
    path = Path(argv[argv.index("-f") + 1])
    assert path.name == BATCH_FILE and path.parent.name.startswith(WORK_PREFIX)
    return str(path), path.read_text(encoding="utf-8")


def _fake_run(fault: str, stop: bool, source: str, batch: str) -> tuple[int | None, bytes, bytes]:
    out: list[str] = []
    err: list[str] = []
    code = 0
    for number, line in enumerate(batch.splitlines()[:16], 1):
        if fault == "echo":
            out.append(line)
        if "1 / 0" in line:
            message = "FEHLER:  22012: Division durch Null" if fault == "localized" else "ERROR:  22012: division by zero"
            err.append(f"psql:{source}:{number}: {message}")
            if stop:
                code = 3
                break
        elif line.startswith("SELECT"):
            out.extend((" psql_batch_error_probe_marker ", "-------------------------------", f" {MARKER}", "(1 row)"))
    if fault == "swallow":
        err.clear()
    if fault == "or_true":
        code = 0
    return code, "\n".join(out).encode("utf-8"), "\n".join(err).encode("utf-8")


def _fake_runner(fault: str, calls: list[int]) -> Runner:
    def run(argv: Sequence[str], payload: bytes, timeout: float) -> tuple[int | None, bytes, bytes]:
        assert MIN_TIMEOUT <= timeout <= MAX_TIMEOUT and argv
        calls.append(len(argv))
        if fault == "missing":
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", argv[0])
        if fault == "denied":
            raise PermissionError(errno.EACCES, "Permission denied", argv[0])
        if fault == "hang":
            return None, b"", b""
        if fault == "refused":
            return CONNECT_EXIT, b"", (f"psql: error: connection to server at \"db\" (10.0.0.5), port 5432 "
                                       f"failed: Connection refused password={DST_PASSWORD}\n").encode()
        source, batch = _fake_source(argv, payload)
        return _fake_run(fault, _fake_stops(argv), source, batch)
    return run


def _dst_command(rng: random.Random, stop: bool) -> str:
    parts = ["psql", "-X"]
    target = rng.choice((f"postgresql://verifier:{DST_PASSWORD}@db:5432/app",
                         f"host=db dbname=app password={DST_PASSWORD}", "app"))
    parts.extend(("-d", target))
    if rng.random() < 0.5:
        parts.append("-q")
    if stop:
        parts.extend(rng.choice(DST_STOP_FLAGS))
    return shlex.join(parts)


def _dst_step(base: Path, rng: random.Random, case: tuple[str, bool]) -> None:
    fault, stop = case
    delivery = rng.choice(DELIVERIES)
    command = _dst_command(rng, stop)
    calls: list[int] = []
    report = build_report(command, delivery, 1.0, base, _fake_runner(fault, calls))
    again = build_report(command, delivery, 1.0, base, _fake_runner(fault, []))
    assert canon(report) == canon(again) and len(calls) == 1
    assert calls[0] == len(psql_argv(command)) + (2 if delivery == "file" else 0)
    assert (report["status"], report["cause"]) == DST_EXPECTED[(fault, stop)], (fault, stop, report)
    assert report["ok"] == (report["status"] == "ok") and report["cleaned"]
    assert DST_PASSWORD not in canon(report) and DST_PASSWORD not in format_text(report)
    assert WORK_PREFIX not in canon(report)
    assert ("hint: " in format_text(report)) == (report["status"] == "error_masked")
    if report["status"] in ("ok", "error_masked"):
        assert report["error_observed"]
        assert report["marker_seen"] == (not stop)
    assert not any(path.name.startswith(WORK_PREFIX) for path in base.iterdir())


def _dst_classify() -> None:
    assert classify(0, f" {MARKER}\n", "ERROR:  division by zero") == ("error_masked", "continued")
    assert classify(0, "", "ERROR:  22012: x") == ("error_masked", "stopped")
    assert classify(1, "", "ERROR:  division by zero") == ("ok", None)
    assert classify(-9, "", "ERROR:  22012") == ("ok", None)
    assert classify(CONNECT_EXIT, "", "server closed the connection") == ("connection_failed", None)
    assert classify(0, f"SELECT 'psql-batch-' || 'error-probe-marker'\n{MARKER}", "") == ("error_not_observed", "exit_0")
    assert classify(None, "", "ERROR:  22012") == ("timeout", None)
    assert redact("postgres://u:p@h/d") == "postgres://u:***@h/d"
    assert redact("host=h password='a b' user=u") == "host=h password=*** user=u"


def _dst_cli(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli_usage(base: Path) -> None:
    code, text, errors = _dst_cli(["--help"])
    assert code == 0 and not errors
    assert all(flag in text for flag in ("--json", "--strict", "--out", "--psql", "--delivery", "--timeout"))
    for bad in (["--timeout", "0"], ["--psql", ""], ["--psql", "psql -f check.sql"],
                ["--psql", "psql --command=SELECT"], ["--psql", "psql 'unterminated"],
                ["--delivery", "pipe"], ["--work", str(base / "missing")]):
        code, text, errors = _dst_cli(bad)
        assert code == 2 and not text and "usage:" in errors, bad
    code, text, errors = _dst_cli(["--psql", f"{base / 'absent-psql'} -X", "--work", str(base), "--strict"])
    assert code == 1 and not errors and "status=launch_failed cause=ENOENT" in text


def _dst_cli_process(base: Path) -> None:
    script = base / "fake_psql.py"
    script.write_text(FAKE_PSQL, encoding="utf-8")
    masked = shlex.join([sys.executable, str(script), "-X", "-d", f"postgres://v:{DST_PASSWORD}@db/app"])
    out = base / "reports" / "masked.json"
    args = ["--psql", masked, "--work", str(base), "--json", "--strict", "--out", str(out)]
    assert _dst_cli(args) == (1, "", "")
    text = out.read_text(encoding="utf-8")
    report = json.loads(text)
    assert text == canon(report) + "\n" and DST_PASSWORD not in text
    assert (report["status"], report["cause"], report["exit"]) == ("error_masked", "continued", 0)
    assert report["marker_seen"] and report["error_observed"] and report["cleaned"]
    stopped = shlex.join([sys.executable, str(script), "-X", "-v", "ON_ERROR_STOP=1"])
    code, text, errors = _dst_cli(["--psql", stopped, "--delivery", "file", "--work", str(base), "--strict"])
    assert code == 0 and not errors, (code, text, errors)
    assert text.startswith("psql batch error probe: status=ok cause=- exit=3 PASS") and "marker_seen=False" in text


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _assert_batch()
    _dst_classify()
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary)
        steps = 0
        for seed in DST_SEEDS:
            rng = random.Random(seed)
            cases = list(DST_CASES)
            rng.shuffle(cases)
            for case in cases:
                _dst_step(base, rng, case)
                steps += 1
        assert steps == len(DST_SEEDS) * len(DST_CASES)
        _dst_cli_usage(base)
        _dst_cli_process(base)


if __name__ == "__main__":
    raise SystemExit(main())
