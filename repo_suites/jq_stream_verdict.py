from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import random
import shlex
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple

from .rt_common import canon

SCHEMA = 1
MIN_RECORDS = 2
MAX_RECORDS = 64
DEFAULT_RECORDS = 3
MAX_RECORD_CHARS = 4096
MAX_ARGV = 256
DEFAULT_TIMEOUT = 60.0
MAX_TIMEOUT = 3600.0
KILL_GRACE = 5.0
SCRATCH_PREFIX = "rs-jq-stream-"
STREAM_NAME = "stream.jsonl"
PLACEHOLDER = "{stream}"
DEFAULT_PASS = '{"ok":true}'
DEFAULT_FAIL = '{"ok":false}'
CASES = ("all_pass", "fail_last", "fail_first")
EXPECTED = {"all_pass": "accepted", "fail_last": "rejected", "fail_first": "rejected"}
MEASURED = ("accepted", "rejected")
UNMEASURED = ("timeout", "launch_error", "crashed")
VERDICTS = {
    ("rejected", "rejected"): "rejects_first_failure",
    ("rejected", "accepted"): "accepts_first_failure",
    ("accepted", "rejected"): "accepts_last_failure",
    ("accepted", "accepted"): "accepts_any_failure",
}
STATUSES = (*VERDICTS.values(), "rejects_all_pass", "unmeasured")
WRITE_FAILED = "write_failed"
CAUSES = frozenset(
    (None, *(f"{case}_{suffix}" for case in CASES for suffix in (*UNMEASURED, WRITE_FAILED)))
)
DST_SEEDS = (3, 19, 2026)
DST_TIMEOUT = 5.0
DST_MAX_RECORDS = 9
DST_KINDS = {
    "last_output": "accepts_first_failure", "slurp_all": "rejects_first_failure",
    "halt_error": "rejects_first_failure", "first_input": "accepts_last_failure",
    "slurp_any": "accepts_any_failure", "no_exit_status": "accepts_any_failure",
    "select_failures": "rejects_all_pass", "compile_error": "rejects_all_pass",
}
DST_FAULTS: dict[str, tuple[str, tuple[str, int | None] | None]] = {
    "write_denied": (WRITE_FAILED, None), "timeout": ("timeout", ("timeout", None)),
    "launch_error": ("launch_error", ("launch_error", None)),
    "crashed": ("crashed", ("crashed", -9)),
}
DST_RECORDS = (
    (DEFAULT_PASS, DEFAULT_FAIL), ('{"status": "pass", "id": 7}', '{"id": 7, "status": "fail"}'),
    ("true", "null"), ('"pass"', '"fail\\nline"'), ("1", "0"), ('[{"ok": true}]', "[]"),
)
GATE_CODE = (
    "import json, sys\n"
    "source = open(sys.argv[2]) if len(sys.argv) > 2 else sys.stdin\n"
    "oks = [bool(json.loads(line)['ok']) for line in source]\n"
    "sys.exit(0 if (oks[-1] if sys.argv[1] == 'last' else all(oks)) else 1)"
)
SLEEP_CODE = "import time\ntime.sleep(30)"
CRASH_CODE = "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)"

Outcome = tuple[str, int | None]
Row = dict[str, Any]


class Ops(NamedTuple):
    write: Callable[[Path, bytes], None]
    run: Callable[[Sequence[str], Path, Path | None, float], Outcome]


class Plan(NamedTuple):
    template: tuple[str, ...]
    records: int
    pass_record: str
    fail_record: str
    timeout: float
    stdin: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.jq_stream_verdict",
        description="Probe a jq gate that must require every record of a stream to pass. Run "
        "it on a stream where every record passes, then on streams whose only failing record "
        "is the last one and then the first one, and require the gate to reject both.",
        epilog="The gate exits 0 to accept and nonzero to reject. {stream} expands to the path "
        "of a JSON Lines file; a gate without {stream} reads the stream on standard input. "
        "jq -e takes its exit status from the last output only, so `jq -e .ok` accepts a "
        "failure in every record but the last; `jq -e -s 'all(.[]; .ok)'` checks every record. "
        "Exit codes: 0 report written, 1 finding or unmeasured probe with --strict, 2 usage or "
        "probe error.",
    )
    parser.add_argument("--gate", required=True, metavar="CMD", help="gate command, shell-split")
    parser.add_argument("--records", type=int, default=DEFAULT_RECORDS, metavar="N",
                        help=f"records in each stream, {MIN_RECORDS} to {MAX_RECORDS} "
                        f"(default: {DEFAULT_RECORDS})")
    parser.add_argument("--pass-record", default=DEFAULT_PASS, metavar="JSON",
                        help=f"record that the gate must accept (default: {DEFAULT_PASS})")
    parser.add_argument("--fail-record", default=DEFAULT_FAIL, metavar="JSON",
                        help=f"record that the gate must reject (default: {DEFAULT_FAIL})")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help=f"limit for each gate run (default: {DEFAULT_TIMEOUT:g})")
    parser.add_argument("--scratch", type=Path, metavar="DIR", help="parent of probe directory")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the report is ok")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _write(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=KILL_GRACE)


def _run(argv: Sequence[str], cwd: Path, stdin: Path | None, timeout: float) -> Outcome:
    assert 0 < len(argv) <= MAX_ARGV and 0 < timeout <= MAX_TIMEOUT
    try:
        with open(os.devnull if stdin is None else stdin, "rb") as source:
            process = subprocess.Popen(
                list(argv), cwd=cwd, stdin=source, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
    except OSError:
        return "launch_error", None
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        return "timeout", None
    _kill_group(process)
    if code < 0:
        return "crashed", code
    return ("accepted" if code == 0 else "rejected"), code


REAL_OPS = Ops(_write, _run)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"JSON constant is not allowed: {name}")


def _record(raw: str, label: str) -> str:
    if len(raw) > MAX_RECORD_CHARS:
        raise ValueError(f"{label} record exceeds {MAX_RECORD_CHARS} characters")
    try:
        text = canon(json.loads(raw, parse_constant=_reject_constant))
        text.encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{label} record is not valid JSON: {exc}") from exc
    assert text and "\n" not in text and "\r" not in text
    return text


def _plan(
    template: Sequence[str], records: int, pass_record: str, fail_record: str, timeout: float
) -> Plan:
    if not 0 < len(template) <= MAX_ARGV:
        raise ValueError(f"gate must have 1 to {MAX_ARGV} arguments, got {len(template)}")
    if not MIN_RECORDS <= records <= MAX_RECORDS:
        raise ValueError(f"records must be in [{MIN_RECORDS}, {MAX_RECORDS}]: {records}")
    if not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be in (0, {MAX_TIMEOUT:g}] seconds: {timeout}")
    passing, failing = _record(pass_record, "pass"), _record(fail_record, "fail")
    if passing == failing:
        raise ValueError(f"pass and fail records must differ: {passing}")
    stdin = not any(PLACEHOLDER in token for token in template)
    return Plan(tuple(template), records, passing, failing, float(timeout), stdin)


def _streams(plan: Plan) -> dict[str, tuple[int | None, bytes]]:
    positions = {"all_pass": None, "fail_last": plan.records - 1, "fail_first": 0}
    streams: dict[str, tuple[int | None, bytes]] = {}
    for case, failing in positions.items():
        lines = [
            plan.fail_record if index == failing else plan.pass_record
            for index in range(plan.records)
        ]
        streams[case] = failing, "".join(line + "\n" for line in lines).encode("utf-8")
    assert tuple(streams) == CASES
    last, first = streams["fail_last"][1], streams["fail_first"][1]
    assert len(last) == len(first) and len({last, first, streams["all_pass"][1]}) == 3
    assert sorted(last.split(b"\n")) == sorted(first.split(b"\n"))
    return streams


def _new_row(case: str, failing: int | None, data: bytes) -> Row:
    return {
        "case": case, "failing_index": failing, "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(), "expect": EXPECTED[case],
        "outcome": None, "exit": None, "errno": None,
    }


def _probe_case(plan: Plan, row: Row, data: bytes, base: Path, ops: Ops) -> str | None:
    path = base / STREAM_NAME
    try:
        ops.write(path, data)
    except OSError as exc:
        row["errno"] = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
        return WRITE_FAILED
    argv = [token.replace(PLACEHOLDER, str(path)) for token in plan.template]
    outcome, code = ops.run(argv, base, path if plan.stdin else None, plan.timeout)
    assert outcome in MEASURED or outcome in UNMEASURED, outcome
    row["outcome"], row["exit"] = outcome, code
    return None if outcome in MEASURED else outcome


def probe_gate(plan: Plan, scratch: Path, ops: Ops) -> tuple[list[Row], str, str | None]:
    assert scratch.is_absolute() and MIN_RECORDS <= plan.records <= MAX_RECORDS
    streams = _streams(plan)
    rows = [_new_row(case, failing, data) for case, (failing, data) in streams.items()]
    for index, row in enumerate(rows):
        case = row["case"]
        base = scratch / f"probe-{index}"
        base.mkdir()
        suffix = _probe_case(plan, row, streams[case][1], base, ops)
        if suffix is not None:
            return rows, "unmeasured", f"{case}_{suffix}"
        if case == "all_pass" and row["outcome"] == "rejected":
            return rows, "rejects_all_pass", None
    return rows, VERDICTS[rows[1]["outcome"], rows[2]["outcome"]], None


def _checked(report: dict[str, Any]) -> dict[str, Any]:
    status, cause, rows = report["status"], report["cause"], report["cases"]
    assert status in STATUSES and cause in CAUSES, report
    assert (status == "unmeasured") == (cause is not None), report
    assert tuple(row["case"] for row in rows) == CASES, report
    outcomes = [row["outcome"] for row in rows]
    ran = sum(outcome is not None for outcome in outcomes)
    assert outcomes[ran:] == [None] * (len(CASES) - ran), report
    failed_write = cause is not None and cause.endswith(WRITE_FAILED)
    settled = ran if cause is None or failed_write else ran - 1
    assert all(outcome in MEASURED for outcome in outcomes[:settled]), report
    assert settled == ran or cause == f"{rows[settled]['case']}_{outcomes[settled]}", report
    assert not failed_write or cause == f"{rows[ran]['case']}_{WRITE_FAILED}", report
    if status == "rejects_all_pass":
        assert outcomes == ["rejected", None, None], report
    elif cause is None:
        assert outcomes[0] == "accepted" and VERDICTS[outcomes[1], outcomes[2]] == status, report
    assert [row["errno"] is not None for row in rows].count(True) == int(failed_write), report
    assert report["ok"] == (outcomes == [EXPECTED[case] for case in CASES]), report
    return report


def build_report(
    template: Sequence[str], *, records: int = DEFAULT_RECORDS, pass_record: str = DEFAULT_PASS,
    fail_record: str = DEFAULT_FAIL, timeout: float = DEFAULT_TIMEOUT,
    scratch: Path | None = None, ops: Ops = REAL_OPS,
) -> dict[str, Any]:
    plan = _plan(template, records, pass_record, fail_record, timeout)
    parent = (Path(tempfile.gettempdir()) if scratch is None else scratch).absolute()
    if not parent.is_dir():
        raise ValueError(f"scratch is not a directory: {parent}")
    with tempfile.TemporaryDirectory(
        prefix=SCRATCH_PREFIX, dir=parent, ignore_cleanup_errors=True
    ) as raw:
        rows, status, cause = probe_gate(plan, Path(raw), ops)
    return _checked({
        "schema": SCHEMA, "gate": list(plan.template),
        "input": "stdin" if plan.stdin else "argument", "records": plan.records,
        "pass_record": plan.pass_record, "fail_record": plan.fail_record,
        "timeout_seconds": plan.timeout, "cases": rows, "status": status, "cause": cause,
        "ok": status == "rejects_first_failure",
    })


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"jq stream verdict probe: records={report['records']} input={report['input']} "
        f"status={report['status']} cause={report['cause'] or '-'} "
        f"{'PASS' if report['ok'] else 'FAIL'}"
    ]
    for row in report["cases"]:
        failing = "-" if row["failing_index"] is None else row["failing_index"]
        code = "-" if row["exit"] is None else row["exit"]
        lines.append(
            f"{row['case']}: failing_index={failing} expect={row['expect']} "
            f"outcome={row['outcome'] or '-'} exit={code} errno={row['errno'] or '-'}"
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
    report = build_report(
        shlex.split(args.gate), records=args.records, pass_record=args.pass_record,
        fail_record=args.fail_record, timeout=args.timeout, scratch=args.scratch, ops=ops,
    )
    return _emit(args, report)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, REAL_OPS)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _jq_exit(kind: str, oks: Sequence[bool]) -> int:
    assert kind in DST_KINDS and MIN_RECORDS <= len(oks) <= MAX_RECORDS
    if kind == "compile_error":
        return 3
    if kind == "halt_error":
        return 0 if all(oks) else 5
    if kind == "no_exit_status":
        return 0
    outputs = {
        "last_output": list(oks), "slurp_all": [all(oks)], "slurp_any": [any(oks)],
        "first_input": list(oks[:1]), "select_failures": [True for ok in oks if not ok],
    }[kind]
    if not outputs:
        return 4
    return 0 if outputs[-1] else 1


class _FakeWorld:
    def __init__(self, kind: str, fault: str | None, fault_case: str, passing: str) -> None:
        assert kind in DST_KINDS and (fault is None or fault in DST_FAULTS)
        self.kind, self.fault, self.fault_index = kind, fault, CASES.index(fault_case)
        self.pass_value = json.loads(passing)
        self.files: dict[Path, bytes] = {}
        self.runs: list[int] = []

    def ops(self) -> Ops:
        return Ops(self.write, self.run)

    def write(self, path: Path, data: bytes) -> None:
        index = int(path.parent.name.removeprefix("probe-"))
        assert path.name == STREAM_NAME and path not in self.files and index == len(self.files)
        if self.fault == "write_denied" and index == self.fault_index:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        self.files[path] = data

    def run(self, argv: Sequence[str], cwd: Path, stdin: Path | None, timeout: float) -> Outcome:
        path = cwd / STREAM_NAME
        index = int(cwd.name.removeprefix("probe-"))
        assert argv[0] == self.kind and timeout == DST_TIMEOUT and index == len(self.runs)
        assert list(argv[1:]) == ([] if stdin == path else [str(path)]), argv
        assert stdin in (None, path) and cwd.is_dir()
        self.runs.append(index)
        injected = DST_FAULTS[self.fault][1] if self.fault is not None else None
        if injected is not None and index == self.fault_index:
            return injected
        text = self.files[path].decode("utf-8")
        assert text.endswith("\n")
        oks = [json.loads(line) == self.pass_value for line in text.split("\n")[:-1]]
        code = _jq_exit(self.kind, oks)
        return ("accepted" if code == 0 else "rejected"), code


def _dst_expected(kind: str, fault: str | None, fault_case: str) -> tuple[str, str | None, int]:
    verdict = DST_KINDS[kind]
    reach = 1 if verdict == "rejects_all_pass" else len(CASES)
    index = CASES.index(fault_case)
    if fault is None or index >= reach:
        return verdict, None, reach
    return "unmeasured", f"{fault_case}_{DST_FAULTS[fault][0]}", index + (fault != "write_denied")


def _dst_check(
    report: Mapping[str, Any], world: _FakeWorld, records: int, pair: tuple[str, str],
    expected: tuple[str, str | None, int],
) -> None:
    status, cause, runs = expected
    assert (report["status"], report["cause"]) == (status, cause), (world.kind, world.fault, report)
    assert world.runs == list(range(runs)) and report["records"] == records
    assert report["ok"] == (status == "rejects_first_failure")
    passing, failing = (canon(json.loads(raw)) for raw in pair)
    rows = report["cases"]
    assert [row["failing_index"] for row in rows] == [None, records - 1, 0]
    written = list(world.files.values())
    for index, row in enumerate(rows):
        lines = [passing] * records
        if row["failing_index"] is not None:
            lines[row["failing_index"]] = failing
        data = "".join(line + "\n" for line in lines).encode("utf-8")
        assert row["sha256"] == hashlib.sha256(data).hexdigest() and row["bytes"] == len(data)
        assert index >= len(written) or written[index] == data, row
        assert (row["outcome"] is not None) == (index < runs), row
        assert (row["errno"] == "EACCES") == (cause == f"{row['case']}_{WRITE_FAILED}"), row


def _dst_seed(root: Path, seed: int) -> set[str]:
    rng = random.Random(seed)
    combos: list[tuple[str, str | None, str]] = [(kind, None, CASES[0]) for kind in DST_KINDS]
    combos.extend((kind, fault, case) for kind in DST_KINDS for fault in DST_FAULTS for case in CASES)
    assert len(combos) == len(DST_KINDS) * (1 + len(DST_FAULTS) * len(CASES))
    rng.shuffle(combos)
    scratch = root / f"seed-{seed}"
    scratch.mkdir(parents=True)
    seen: set[str] = set()
    for kind, fault, fault_case in combos:
        records = rng.randint(MIN_RECORDS, DST_MAX_RECORDS)
        pair = rng.choice(DST_RECORDS)
        template = (kind,) if rng.random() < 0.5 else (kind, PLACEHOLDER)
        expected = _dst_expected(kind, fault, fault_case)
        renders: list[str] = []
        for _ in range(2):
            world = _FakeWorld(kind, fault, fault_case, pair[0])
            report = build_report(
                template, records=records, pass_record=pair[0], fail_record=pair[1],
                timeout=DST_TIMEOUT, scratch=scratch, ops=world.ops(),
            )
            _dst_check(report, world, records, pair, expected)
            assert report["input"] == ("stdin" if len(template) == 1 else "argument")
            assert not any(scratch.iterdir())
            renders.append(canon(report))
        assert renders[0] == renders[1]
        seen.update((expected[0], str(expected[1]), "stdin" if len(template) == 1 else "argument"))
    return seen


def _dst_bounds(root: Path) -> None:
    scratch = root / "bounds"
    scratch.mkdir()
    for records in (MIN_RECORDS, MAX_RECORDS):
        world = _FakeWorld("last_output", None, CASES[0], DEFAULT_PASS)
        report = build_report(("last_output", PLACEHOLDER), records=records, timeout=DST_TIMEOUT,
                              scratch=scratch, ops=world.ops())
        assert report["status"] == "accepts_first_failure" and world.runs == [0, 1, 2]
        assert [row["exit"] for row in report["cases"]] == [0, 1, 0] and not report["ok"]
    world = _FakeWorld("slurp_all", None, CASES[0], DEFAULT_PASS)
    invalid: tuple[dict[str, Any], ...] = (
        {"records": MIN_RECORDS - 1}, {"records": MAX_RECORDS + 1}, {"timeout": 0.0},
        {"timeout": float("nan")}, {"timeout": MAX_TIMEOUT * 2}, {"pass_record": "{"},
        {"fail_record": "Infinity"}, {"fail_record": "1e999"}, {"fail_record": '{"ok": true}'},
        {"pass_record": '"' + "x" * MAX_RECORD_CHARS + '"'}, {"scratch": scratch / "missing"},
    )
    for options in invalid:
        merged: dict[str, Any] = {"scratch": scratch, "timeout": DST_TIMEOUT, **options}
        try:
            build_report(("slurp_all",), ops=world.ops(), **merged)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid options accepted: {options}")
    for template in ((), ("slurp_all",) * (MAX_ARGV + 1)):
        try:
            build_report(template, scratch=scratch, ops=world.ops())
        except ValueError:
            pass
        else:
            raise AssertionError("invalid gate accepted")
    assert not world.runs and not world.files and not any(scratch.iterdir())


def _script(code: str, *args: str) -> list[str]:
    return [sys.executable, "-I", "-S", "-c", code, *args]


def _dst_real(root: Path) -> None:
    scratch = root / "real"
    scratch.mkdir()
    cases = (
        (_script(GATE_CODE, "last", PLACEHOLDER), DST_TIMEOUT, ("accepts_first_failure", None),
         [0, 1, 0]),
        (_script(GATE_CODE, "all"), DST_TIMEOUT, ("rejects_first_failure", None), [0, 1, 1]),
        (_script(CRASH_CODE), DST_TIMEOUT, ("unmeasured", "all_pass_crashed"), [-9, None, None]),
        (_script(SLEEP_CODE), 0.2, ("unmeasured", "all_pass_timeout"), [None, None, None]),
        ([str(root / "missing-gate"), PLACEHOLDER], DST_TIMEOUT,
         ("unmeasured", "all_pass_launch_error"), [None, None, None]),
    )
    for template, timeout, expected, codes in cases:
        report = build_report(template, timeout=timeout, scratch=scratch)
        assert (report["status"], report["cause"]) == expected, report
        assert [row["exit"] for row in report["cases"]] == codes, report
        assert report["ok"] == (expected[0] == "rejects_first_failure")
        assert report["input"] == ("argument" if PLACEHOLDER in template else "stdin")
        assert not any(scratch.iterdir())


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli_errors(root: Path, gate: tuple[str, ...]) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--gate", "--records", "--strict", "--json", "--out"))
    invalid = (
        (), ("--gate",), ("--gate", ""), ("--gate", "'unclosed"), (*gate, "--records", "1"),
        (*gate, "--records", str(MAX_RECORDS + 1)), (*gate, "--records", "x"),
        (*gate, "--timeout", "0"), (*gate, "--timeout", "nan"), (*gate, "--timeout", "inf"),
        (*gate, "--pass-record", "{"), (*gate, "--fail-record", "NaN"),
        (*gate, "--fail-record", DEFAULT_PASS), (*gate, "--pass-record", '{"ok": false}'),
        (*gate, "--scratch", str(root / "missing")), (*gate, "--unknown"),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(gate)
    assert args.records == DEFAULT_RECORDS and args.timeout == DEFAULT_TIMEOUT
    assert args.pass_record == DEFAULT_PASS and args.fail_record == DEFAULT_FAIL
    assert args.out is None and args.scratch is None and not args.strict and not args.json


def _dst_cli(root: Path) -> None:
    scratch = root / "cli"
    scratch.mkdir()
    gate = ("--gate", shlex.join(_script(GATE_CODE, "all", PLACEHOLDER)))
    _dst_cli_errors(root, gate)
    base = (*gate, "--scratch", str(scratch))
    code, output, errors = _capture(lambda: main((*base, "--json")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    assert report["status"] == "rejects_first_failure" and report["input"] == "argument"
    target = root / "nested" / "report.json"
    argv = (*base, "--json", "--strict", "--records", "5", "--out", str(target))
    code, output, errors = _capture(lambda: main(argv))
    assert code == 0 and output == "" and errors == ""
    written = target.read_text(encoding="utf-8")
    assert written == canon(json.loads(written)) + "\n" and json.loads(written)["records"] == 5
    stdin_gate = shlex.join(_script(GATE_CODE, "last"))
    argv = ("--gate", stdin_gate, "--scratch", str(scratch), "--strict",
            "--pass-record", '{"ok": 1}', "--fail-record", '{"ok": 0}')
    code, output, errors = _capture(lambda: main(argv))
    assert code == 1 and errors == "" and output.startswith("jq stream verdict probe")
    assert "input=stdin status=accepts_first_failure cause=- FAIL" in output
    assert "fail_first: failing_index=0 expect=rejected outcome=accepted exit=0" in output
    fake = ("--gate", "last_output {stream}", "--timeout", str(DST_TIMEOUT),
            "--scratch", str(scratch))
    flag_cases = (
        ((), None, 0, "accepts_first_failure"), (("--strict",), None, 1, "accepts_first_failure"),
        (("--strict", "--json"), None, 1, "accepts_first_failure"),
        (("--strict",), "timeout", 1, "fail_first_timeout"), ((), "crashed", 0, "fail_first_crashed"),
    )
    for flags, fault, expected, needle in flag_cases:
        args = build_parser().parse_args((*fake, *flags))
        world = _FakeWorld("last_output", fault, "fail_first", DEFAULT_PASS)
        code, output, errors = _capture(lambda args=args, world=world: _execute(args, world.ops()))
        assert code == expected and errors == "" and needle in output, (flags, fault, output)
        assert world.runs == [0, 1, 2] and not any(scratch.iterdir())


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-jq-stream-dst-", dir=root) as raw:
        scratch = Path(raw).absolute()
        seen: set[str] = set()
        for seed in DST_SEEDS:
            seen.update(_dst_seed(scratch / "sim", seed))
        missing = {*STATUSES, *(str(cause) for cause in CAUSES), "stdin", "argument"} - seen
        assert not missing, sorted(missing)
        _dst_bounds(scratch)
        _dst_real(scratch)
        _dst_cli(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
