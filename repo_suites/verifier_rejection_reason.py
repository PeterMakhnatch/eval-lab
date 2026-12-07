from __future__ import annotations

import argparse
import json
import math
import os
import random
import shlex
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import IO, Any

from .rt_common import canon, sha256_text

SCHEMA = 1
PLACEHOLDER = "{subject}"
ENV_SUBJECT = "RS_REJECTION_SUBJECT"
SUBJECT_NAME = "subject"
RECORD_NAME = "record.jsonl"
DEFAULT_EXIT = 2
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 600.0
MAX_ARGS = 256
MAX_TEXT = 4096
MAX_INPUT_BYTES = 1 << 20
MAX_INVOCATIONS = 1024
MAX_RECORD_BYTES = 256 * 1024
DST_SEEDS = (17, 4099, 20261207)
DST_ROUNDS = 8
REFUSED = "declared-rejection-refused"
UNRELATED = "unrelated-exception-accepted"
KILLED = "killed-process-accepted"
NOT_INVOKED = "subject-not-invoked"
TIMEOUT = "gate-timeout"
MISMATCH = "input-mismatch"
DOUBLES = (("declared", "pass", REFUSED), ("unrelated", "fail", UNRELATED), ("killed", "fail", KILLED))
DETAILS = {
    REFUSED: "the gate failed although the subject gave the declared rejection",
    UNRELATED: "the gate passed although the subject raised an unrelated exception",
    KILLED: "the gate passed although SIGKILL ended the subject",
    NOT_INVOKED: "the gate did not run the subject double, so its verdict is unmeasured",
    TIMEOUT: "the gate did not exit before the timeout, so its verdict is unmeasured",
    MISMATCH: "the subject got an input that differs from the first measured run",
}
INPUT_KEYS = frozenset(("argc", "args", "stdin"))
Launch = Callable[[Sequence[str], Path | None, Mapping[str, str], float, IO[bytes] | int], int | None]

DOUBLE_SOURCE = """\
import hashlib, json, os, signal, sys
config = json.loads(sys.argv[1])
def _digest(data):
    return hashlib.sha256(data).hexdigest()
def _argument(value):
    try:
        if os.path.isfile(value):
            with open(value, "rb") as stream:
                return "file:" + _digest(stream.read(config["limit"]))
    except OSError:
        pass
    return "text:" + _digest(os.fsencode(value))
arguments = [_argument(value) for value in sys.argv[2:]]
data = b"" if sys.stdin is None else sys.stdin.buffer.read(config["limit"])
row = {"argc": len(arguments), "args": _digest(" ".join(arguments).encode("ascii")), "stdin": _digest(data)}
fd = os.open(config["record"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
os.write(fd, (json.dumps(row, sort_keys=True) + chr(10)).encode("ascii"))
os.close(fd)
if config["double"] == "killed":
    os.kill(os.getpid(), signal.SIGKILL)
if config["double"] == "unrelated":
    raise RuntimeError("rs-probe: a failure unrelated to the declared rejection")
for fd, key in ((1, "stdout"), (2, "stderr")):
    try:
        os.write(fd, config[key].encode("utf-8"))
    except OSError:
        pass
sys.exit(config["exit"])
"""


@dataclass(frozen=True)
class Declared:
    exit: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class Observation:
    exit_code: int | None
    inputs: tuple[dict[str, Any], ...]


def _exit_status(raw: str) -> int:
    message = "must be an integer from 1 to 255"
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not 1 <= value <= 255:
        raise argparse.ArgumentTypeError(message)
    return value


def _timeout(raw: str) -> float:
    message = f"must be a finite number above 0 and at most {MAX_TIMEOUT:g}"
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_rejection_reason",
        description="Run a negative-test gate 3 times against a subject double that gets the same "
        "invalid input. The gate must pass when the double gives the declared rejection, and must "
        "fail when the double raises an unrelated exception or is killed.",
        epilog="Executes the gate: use it only with trusted verifier code. The gate must run the "
        f"subject as a command. Each {PLACEHOLDER} in the gate arguments becomes the path of the "
        f"double, and {ENV_SUBJECT} holds the same path. The unrelated double raises RuntimeError "
        "(a traceback and exit status 1). The killed double sends SIGKILL to itself. The double "
        "reads its standard input to the end and records digests of that input and of its "
        "arguments; an argument that names a regular file counts by its content. The first input "
        "of each run must be the same. A run in which the gate does not start the double, or does "
        "not exit before the timeout, is unmeasured and is a finding. This command exits 0 unless "
        "--strict finds a problem, and 2 on a usage error.",
    )
    parser.add_argument("gate", nargs="+", help="gate command and its arguments; put them after --")
    parser.add_argument("--reject-exit", type=_exit_status, default=DEFAULT_EXIT, metavar="STATUS",
                        help=f"exit status of the declared rejection, 1..255 (default: {DEFAULT_EXIT})")
    parser.add_argument("--reject-stderr", default="", metavar="TEXT",
                        help="text that the declared rejection writes to standard error")
    parser.add_argument("--reject-stdout", default="", metavar="TEXT",
                        help="text that the declared rejection writes to standard output")
    parser.add_argument("--cwd", type=Path, help="working directory of the gate")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help=f"deadline for each gate run (default: {DEFAULT_TIMEOUT:g})")
    parser.add_argument("--log", type=Path, help="write the gate output of all 3 runs here; the default discards it")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on a wrong or unmeasured gate verdict")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _line(text: str) -> str:
    return text if not text or text.endswith("\n") else text + "\n"


def _install_double(home: Path, double: str, declared: Declared) -> Path:
    assert sys.executable and home.is_absolute() and home.is_dir()
    config = json.dumps({
        "double": double,
        "exit": declared.exit,
        "limit": MAX_INPUT_BYTES,
        "record": str(home / RECORD_NAME),
        "stderr": _line(declared.stderr),
        "stdout": _line(declared.stdout),
    }, sort_keys=True)
    command = shlex.join((sys.executable, "-I", "-S", "-c", DOUBLE_SOURCE, config))
    subject = home / SUBJECT_NAME
    subject.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
    subject.chmod(0o755)
    return subject


def _parse_input(raw: bytes) -> dict[str, Any]:
    try:
        row = json.loads(raw)
    except (ValueError, RecursionError):
        row = None
    if not (
        isinstance(row, dict) and row.keys() == INPUT_KEYS and type(row["argc"]) is int
        and all(isinstance(row[key], str) and len(row[key]) == 64 for key in ("args", "stdin"))
    ):
        raise ValueError("the subject double's record holds a malformed row")
    return row


def _read_record(path: Path) -> tuple[dict[str, Any], ...]:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_RECORD_BYTES + 1)
    except FileNotFoundError:
        return ()
    lines = data.split(b"\n")
    if len(data) > MAX_RECORD_BYTES or lines.pop() or len(lines) > MAX_INVOCATIONS:
        raise ValueError(f"the subject double's record is truncated or exceeds {MAX_INVOCATIONS} runs")
    return tuple(_parse_input(line) for line in lines)


def _launch(
    argv: Sequence[str], cwd: Path | None, env: Mapping[str, str], timeout: float, sink: IO[bytes] | int
) -> int | None:
    proc = subprocess.Popen(
        list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=sink,
        stderr=subprocess.STDOUT, start_new_session=True,
    )
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        return None


def _observe(
    directory: Path, double: str, gate: Sequence[str], declared: Declared, cwd: Path | None,
    timeout: float, sink: IO[bytes] | int, launch: Launch,
) -> Observation:
    home = directory / double
    home.mkdir()
    subject = str(_install_double(home, double, declared))
    argv = [part.replace(PLACEHOLDER, subject) for part in gate]
    if not isinstance(sink, int):
        sink.write(f"== {double} ==\n".encode("ascii"))
    exit_code = launch(argv, cwd, {**os.environ, ENV_SUBJECT: subject}, timeout, sink)
    assert exit_code is None or type(exit_code) is int
    return Observation(exit_code, _read_record(home / RECORD_NAME))


def _codes(expected: str, wrong: str, observed: str, first: Any, reference: Any) -> list[str]:
    codes: list[str] = []
    if observed == "timeout":
        codes.append(TIMEOUT)
    elif first is None:
        codes.append(NOT_INVOKED)
    elif observed != expected:
        codes.append(wrong)
    if first is not None and first != reference:
        codes.append(MISMATCH)
    return codes


def build_report(
    gate: Sequence[str], declared: Declared, observations: Sequence[Observation]
) -> dict[str, Any]:
    assert len(observations) == len(DOUBLES)
    reference = next((seen.inputs[0] for seen in observations if seen.inputs), None)
    probes: list[dict[str, Any]] = []
    findings: list[dict[str, str]] = []
    for (double, expected, wrong), seen in zip(DOUBLES, observations, strict=True):
        observed = "timeout" if seen.exit_code is None else "pass" if seen.exit_code == 0 else "fail"
        first = seen.inputs[0] if seen.inputs else None
        codes = _codes(expected, wrong, observed, first, reference)
        findings.extend({"code": code, "double": double, "detail": DETAILS[code]} for code in codes)
        probes.append({
            "double": double,
            "expected": expected,
            "observed": observed,
            "gate_exit": seen.exit_code,
            "invocations": len(seen.inputs),
            "input": first,
            "ok": not codes,
        })
    return {
        "schema": SCHEMA,
        "gate": list(gate),
        "declared": {"exit": declared.exit, "stdout": declared.stdout, "stderr": declared.stderr},
        "probes": probes,
        "findings": findings,
        "finding_count": len(findings),
        "ok": not findings,
    }


def probe_gate(
    gate: Sequence[str],
    declared: Declared,
    *,
    cwd: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    log: Path | None = None,
    root: Path | None = None,
    launch: Launch = _launch,
) -> dict[str, Any]:
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    assert type(declared.exit) is int and 1 <= declared.exit <= 255
    if not gate or not gate[0] or len(gate) > MAX_ARGS:
        raise ValueError(f"expected a gate command with at most {MAX_ARGS} arguments")
    if max(len(text.encode("utf-8")) for text in (declared.stdout, declared.stderr)) > MAX_TEXT:
        raise ValueError(f"the declared rejection text exceeds {MAX_TEXT} bytes")
    if cwd is not None and not cwd.is_dir():
        raise ValueError(f"not a directory: {cwd}")
    with ExitStack() as stack:
        temporary = stack.enter_context(tempfile.TemporaryDirectory(prefix="rs-rejection-reason-", dir=root))
        directory = Path(temporary).resolve()
        sink: IO[bytes] | int = subprocess.DEVNULL
        if log is not None:
            log.parent.mkdir(parents=True, exist_ok=True)
            sink = stack.enter_context(log.open("wb", buffering=0))
        observations = [
            _observe(directory, double, gate, declared, cwd, timeout, sink, launch)
            for double, _, _ in DOUBLES
        ]
    return build_report(gate, declared, observations)


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [f"{verdict} findings={report['finding_count']} declared_exit={report['declared']['exit']}"]
    for row in report["probes"]:
        code = "-" if row["gate_exit"] is None else row["gate_exit"]
        lines.append(
            f"{row['double']} expected={row['expected']} observed={row['observed']} "
            f"gate_exit={code} invocations={row['invocations']}"
        )
    lines.extend(f"{row['code']} [{row['double']}]: {row['detail']}" for row in report["findings"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    declared = Declared(args.reject_exit, args.reject_stdout, args.reject_stderr)
    try:
        report = probe_gate(args.gate, declared, cwd=args.cwd, timeout=args.timeout, log=args.log)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


DST_STRICT = """\
n=0
if [ -f count ]; then read -r n < count; fi
printf '%s\\n' "$((n + 1))" > count
printf '%s\\n' '{"cursor": -1}' > "case-$n.json"
"$1" --config "case-$n.json" < bad.json > out.txt 2> err.txt
[ "$?" -eq 2 ] || exit 1
read -r out < out.txt
read -r err < err.txt
[ "$out" = 'rejected' ] || exit 1
case "$err" in *"invalid cursor '-1'"*) exit 0;; esac
exit 1
"""
DST_SLOPPY = 'if "$1" < bad.json 2>/dev/null; then exit 1; fi\nexit 0\n'
DST_CODE_ONLY = '"$1" < bad.json 2>/dev/null\n[ "$?" -eq 1 ]\n'
DST_REFUSE = f'"${ENV_SUBJECT}" < bad.json\nexit 1\n'
DST_IDLE = "exit 0\n"
DST_DRIFT = """\
n=0
if [ -f drift ]; then read -r n < drift; fi
printf '%s\\n' "$((n + 1))" > drift
printf '%s\\n' "$n" | "$1" 2>/dev/null
[ "$?" -eq 2 ]
"""


def _dst_cli(*args: str) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(args)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_gate(fixture: Path, name: str, body: str) -> tuple[str, ...]:
    path = fixture / f"{name}.sh"
    path.write_text(body, encoding="utf-8")
    return ("sh", str(path), PLACEHOLDER)


def _dst_codes(report: Mapping[str, Any]) -> list[tuple[str, str]]:
    assert report["schema"] == SCHEMA and report["finding_count"] == len(report["findings"])
    assert report["ok"] is (not report["findings"])
    assert [row["double"] for row in report["probes"]] == [double for double, _, _ in DOUBLES]
    assert all(row["detail"] == DETAILS[row["code"]] for row in report["findings"])
    failed = {row["double"] for row in report["findings"]}
    assert all(row["ok"] is (row["double"] not in failed) for row in report["probes"])
    return [(row["code"], row["double"]) for row in report["findings"]]


def _dst_real(fixture: Path) -> None:
    names = [double for double, _, _ in DOUBLES]
    strict = ("--reject-stdout", "rejected", "--reject-stderr", "invalid cursor '-1'")
    scenarios: tuple[tuple[str, str, tuple[str, ...], list[tuple[str, str]], list[int]], ...] = (
        ("strict", DST_STRICT, strict, [], [0, 1, 1]),
        ("sloppy", DST_SLOPPY, (), [(UNRELATED, "unrelated"), (KILLED, "killed")], [0, 0, 0]),
        ("code-only", DST_CODE_ONLY, ("--reject-exit", "1"), [(UNRELATED, "unrelated")], [0, 0, 1]),
        ("drift", DST_DRIFT, (), [(MISMATCH, "unrelated"), (MISMATCH, "killed")], [0, 1, 1]),
        ("idle", DST_IDLE, (), [(NOT_INVOKED, name) for name in names], [0, 0, 0]),
    )
    for index, (name, body, options, expected, exits) in enumerate(scenarios):
        flags = ("--strict",) if index % 2 else ()
        gate = _dst_gate(fixture, name, body)
        code, text, errors = _dst_cli("--cwd", str(fixture), "--json", *flags, *options, "--", *gate)
        report = json.loads(text)
        assert not errors and text == canon(report) + "\n"
        assert code == int(bool(flags) and bool(expected)), (name, code)
        assert _dst_codes(report) == expected, (name, report["findings"])
        probes = report["probes"]
        assert [row["gate_exit"] for row in probes] == exits and report["gate"] == list(gate)
        assert [row["invocations"] for row in probes] == [int(name != "idle")] * 3
        inputs = [row["input"] for row in probes]
        if name == "idle":
            assert inputs == [None] * 3
        else:
            assert all(row.keys() == INPUT_KEYS for row in inputs)
            assert (inputs[0] == inputs[1] == inputs[2]) is (name != "drift")
            assert inputs[0]["argc"] == (2 if name == "strict" else 0)


def _dst_outputs(fixture: Path) -> None:
    gate = _dst_gate(fixture, "refuse", DST_REFUSE)[:2]
    out, log = fixture / "nested" / "report.txt", fixture / "logs" / "gate.log"
    base = ("--cwd", str(fixture), "--strict", "--log", str(log))
    code, text, errors = _dst_cli(*base, "--out", str(out), "--", *gate)
    assert code == 1 and not text and not errors
    written = out.read_text(encoding="utf-8").splitlines()
    assert written[0] == "FAIL findings=1 declared_exit=2" and len(written) == 5
    assert written[1] == "declared expected=pass observed=fail gate_exit=1 invocations=1"
    assert written[4] == f"{REFUSED} [declared]: {DETAILS[REFUSED]}"
    sections = log.read_bytes().split(b"== ")
    assert [part.split(b" ==\n")[0] for part in sections[1:]] == [b"declared", b"unrelated", b"killed"]
    assert b"RuntimeError: rs-probe" in sections[2] and b"RuntimeError" not in sections[1] + sections[3]
    assert _launch(("sh", "-c", "sleep 30"), None, os.environ, 0.05, subprocess.DEVNULL) is None


def _dst_usage(fixture: Path) -> None:
    code, text, errors = _dst_cli("--help")
    assert code == 0 and not errors and PLACEHOLDER in text and ENV_SUBJECT in text
    flags = ("--reject-exit", "--reject-stderr", "--reject-stdout", "--cwd", "--timeout", "--log",
             "--json", "--strict", "--out")
    assert all(flag in text for flag in flags)
    gate = ("--", "sh", "-c", "exit 0")
    bad: tuple[tuple[str, ...], ...] = (
        (),
        ("--reject-exit", "0", *gate),
        ("--reject-exit", "256", *gate),
        ("--reject-exit", "two", *gate),
        ("--timeout", "0", *gate),
        ("--timeout", "nan", *gate),
        ("--timeout", "601", *gate),
        ("--reject-stderr", "x" * (MAX_TEXT + 1), *gate),
        ("--cwd", str(fixture / "absent"), *gate),
        ("--", str(fixture / "absent-gate"), PLACEHOLDER),
        ("--", ""),
    )
    for args in bad:
        code, text, errors = _dst_cli(*args)
        assert code == 2 and not text and "error:" in errors, args
    args = build_parser().parse_args(gate)
    assert args.gate == list(gate[1:]) and args.reject_exit == DEFAULT_EXIT
    assert args.reject_stderr == args.reject_stdout == "" and args.timeout == DEFAULT_TIMEOUT
    assert args.cwd is None and args.log is None and args.out is None
    assert not args.json and not args.strict


def _dst_row(token: str) -> bytes:
    row = {"argc": 0, "args": sha256_text("arguments"), "stdin": sha256_text(token)}
    return (canon(row) + "\n").encode("ascii")


def _dst_fake(plan: Sequence[tuple[int | None, bytes]]) -> Launch:
    steps = iter(plan)

    def launch(
        argv: Sequence[str], cwd: Path | None, env: Mapping[str, str], timeout: float, sink: IO[bytes] | int
    ) -> int | None:
        subject = Path(env[ENV_SUBJECT])
        assert argv == ["gate", str(subject), f"--subject={subject}"] and os.access(subject, os.X_OK)
        assert cwd is None and timeout == DEFAULT_TIMEOUT and sink == subprocess.DEVNULL
        exit_code, record = next(steps)
        if record:
            (subject.parent / RECORD_NAME).write_bytes(record)
        return exit_code

    return launch


def _dst_simulation(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    gate = ("gate", PLACEHOLDER, f"--subject={PLACEHOLDER}")
    declared = Declared(DEFAULT_EXIT, "", "invalid")
    for _ in range(DST_ROUNDS):
        plan: list[tuple[int | None, bytes]] = []
        expected: list[tuple[str, str]] = []
        reference = ""
        for double, wanted, wrong in DOUBLES:
            exit_code = rng.choice((0, 0, 1, 2, -9, None))
            token = rng.choice(("same", "same", "same", "other"))
            count = rng.choice((0, 1, 1, 3))
            plan.append((exit_code, _dst_row(token) * count))
            if exit_code is None:
                expected.append((TIMEOUT, double))
            elif count == 0:
                expected.append((NOT_INVOKED, double))
            elif (exit_code == 0) != (wanted == "pass"):
                expected.append((wrong, double))
            reference = reference or (token if count else "")
            if count and token != reference:
                expected.append((MISMATCH, double))
        first, second = (probe_gate(gate, declared, root=root, launch=_dst_fake(plan)) for _ in range(2))
        assert canon(first) == canon(second), seed
        assert _dst_codes(first) == expected, (seed, plan)
        assert [row["gate_exit"] for row in first["probes"]] == [code for code, _ in plan]
        assert first == json.loads(canon(first)) and format_text(first).count("\n") == 3 + len(expected)
    assert not any(root.glob("rs-rejection-reason-*"))


def _dst_record_faults(root: Path) -> None:
    gate = ("gate", PLACEHOLDER, f"--subject={PLACEHOLDER}")
    declared = Declared(DEFAULT_EXIT, "", "")
    row = _dst_row("same")
    faults = (b"{", row[:-1], b"[]\n", row.replace(b'"argc":0', b'"argc":"0"'), b"\n",
              row * (MAX_INVOCATIONS + 1), b" " * (MAX_RECORD_BYTES + 1))
    for record in faults:
        try:
            probe_gate(gate, declared, root=root, launch=_dst_fake([(0, record)]))
        except ValueError as exc:
            assert "record" in str(exc)
        else:
            raise AssertionError(f"accepted a damaged record: {record[:40]!r}")
    report = probe_gate(gate, declared, root=root, launch=_dst_fake([(0, row * MAX_INVOCATIONS), (1, row), (-9, row)]))
    assert report["ok"] and [probe["invocations"] for probe in report["probes"]] == [MAX_INVOCATIONS, 1, 1]
    assert not any(root.glob("rs-rejection-reason-*"))


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    for seed in DST_SEEDS:
        _dst_simulation(root, seed)
    _dst_record_faults(root)
    with tempfile.TemporaryDirectory(prefix="rejection reason ", dir=root) as directory:
        fixture = Path(directory).resolve()
        (fixture / "bad.json").write_text('{"cursor": -1}\n', encoding="utf-8")
        _dst_usage(fixture)
        _dst_real(fixture)
        _dst_outputs(fixture)


if __name__ == "__main__":
    raise SystemExit(main())
