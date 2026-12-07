from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import random
import shlex
import shutil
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
MAX_FILE_BYTES = 64 << 20
MAX_OFFSETS = 16
MAX_ARGV = 256
DEFAULT_TIMEOUT = 60.0
MAX_TIMEOUT = 3600.0
KILL_GRACE = 5.0
SCRATCH_PREFIX = "rs-equal-stat-"
REPLACEMENTS = (0x7E, 0x21)
STATUSES = ("rejects_change", "accepts_change", "rejects_identical", "unmeasured")
MEASURED = ("rejects_change", "accepts_change")
FINDINGS = ("accepts_change", "rejects_identical")
BASELINE_OUTCOMES: dict[str, tuple[str, str | None]] = {
    "rejected": ("rejects_identical", None), "timeout": ("unmeasured", "baseline_timeout"),
    "launch_error": ("unmeasured", "baseline_launch_error"),
    "crashed": ("unmeasured", "baseline_crashed"),
}
MUTATED_OUTCOMES: dict[str, tuple[str, str | None]] = {
    "accepted": ("accepts_change", None), "rejected": ("rejects_change", None),
    "timeout": ("unmeasured", "mutated_timeout"),
    "launch_error": ("unmeasured", "mutated_launch_error"),
    "crashed": ("unmeasured", "mutated_crashed"),
}
STAGE_CAUSES = ("copy_failed", "actual_modified", "mutate_failed", "stat_not_preserved")
MUTATED_FAILURES = frozenset(cause for _, cause in MUTATED_OUTCOMES.values() if cause)
CAUSES = frozenset(
    (None, *STAGE_CAUSES, *(cause for _, cause in BASELINE_OUTCOMES.values()), *MUTATED_FAILURES)
)
DST_SEEDS = (5, 17, 42, 2026, 90001)
DST_STEPS = 12
DST_TIMEOUT = 5.0
DST_HEAD = 4
DST_MTIME_NS = 1_700_000_000_123_456_789
DST_KINDS = ("exact", "shallow", "cached", "head", "always", "never", "toucher", "slow", "missing",
             "crash")
DST_FAULTS = ("none", "copy_denied", "mutate_denied", "coarse_clock", "mutated_timeout")
DST_FAULT_CAUSES = {"mutate_denied": "mutate_failed", "coarse_clock": "stat_not_preserved",
                    "mutated_timeout": "mutated_timeout"}
EXACT_CODE = "import sys\na, b = (open(p, 'rb').read() for p in sys.argv[1:3])\nsys.exit(a != b)"
SHALLOW_CODE = "import filecmp, sys\nsys.exit(not filecmp.cmp(sys.argv[1], sys.argv[2]))"
SLEEP_CODE = "import time\ntime.sleep(30)"
CRASH_CODE = "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)"
APPEND_CODE = "import sys\nopen(sys.argv[1], 'ab').write(b'x')"

Stamp = tuple[int, int]
Verdict = tuple[str, int | None]
Row = dict[str, Any]
DST_FAILURES: dict[str, Verdict] = {"slow": ("timeout", None), "missing": ("launch_error", None),
                                    "crash": ("crashed", -9)}


class Ops(NamedTuple):
    copy: Callable[[Path, Path], None]
    run: Callable[[Sequence[str], Path, float], Verdict]
    stamp: Callable[[Path], Stamp]
    digest: Callable[[Path], str]
    mutate: Callable[[Path, int, int, Stamp], None]


class Plan(NamedTuple):
    source: Path
    name: str
    size: int
    sha256: str
    template: tuple[str, ...]
    timeout: float


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_equal_stat_bytes",
        description="Run an exact-file verifier on an identical copy of the expected file, then "
        "change 1 byte of that copy in place while keeping its size and modification time, and "
        "require the verifier to reject it.",
        epilog="The verifier exits 0 to accept and nonzero to reject. {actual}, {expected} and "
        "{workspace} expand to probe paths. The verifier runs in {workspace}, where the actual "
        "file has --name. Inode and ctime still change. Exit codes: 0 report written, 1 findings "
        "or unmeasured probes with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--expected", type=Path, required=True, metavar="PATH",
                        help="reference file that the verifier must match byte for byte")
    parser.add_argument("--verifier", required=True, metavar="CMD", help="command, shell-split")
    parser.add_argument("--name", help="file name of the actual copy (default: expected name)")
    parser.add_argument("--offset", dest="offsets", action="append", type=int, metavar="N",
                        help="byte offset to change (repeatable; default: first, middle, last)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help=f"limit for each verifier run (default: {DEFAULT_TIMEOUT:g})")
    parser.add_argument("--scratch", type=Path, metavar="DIR", help="parent of probe directory")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the report is ok")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file, not stdout")
    return parser


def _copy(source: Path, target: Path) -> None:
    shutil.copyfile(source, target)
    info = os.stat(source)
    os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))


def _stamp(path: Path) -> Stamp:
    info = os.stat(path)
    return info.st_size, info.st_mtime_ns


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _mutate(path: Path, offset: int, value: int, stamp: Stamp) -> None:
    assert 0 <= offset < stamp[0] and 0 <= value <= 255
    with path.open("r+b") as handle:
        handle.seek(offset)
        handle.write(bytes((value,)))
    os.utime(path, ns=(os.stat(path).st_atime_ns, stamp[1]))


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=KILL_GRACE)


def _run(argv: Sequence[str], cwd: Path, timeout: float) -> Verdict:
    assert 0 < len(argv) <= MAX_ARGV and 0 < timeout <= MAX_TIMEOUT
    try:
        process = subprocess.Popen(
            list(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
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


REAL_OPS = Ops(_copy, _run, _stamp, _digest, _mutate)


def _byte_at(path: Path, offset: int) -> int:
    with path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read(1)
    if len(data) != 1:
        raise ValueError(f"expected file shrank below offset {offset}: {path}")
    return data[0]


def _plan(
    source: Path, template: Sequence[str], name: str | None, offsets: Sequence[int],
    timeout: float,
) -> tuple[Plan, tuple[tuple[int, int], ...]]:
    absolute = source.absolute()
    if not absolute.is_file():
        raise ValueError(f"expected file is not a regular file: {source}")
    size = absolute.stat().st_size
    if not 1 <= size <= MAX_FILE_BYTES:
        raise ValueError(f"expected file size must be in [1, {MAX_FILE_BYTES}] bytes: {size}")
    if not 0 < len(template) <= MAX_ARGV:
        raise ValueError(f"verifier must have 1 to {MAX_ARGV} arguments, got {len(template)}")
    if not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be in (0, {MAX_TIMEOUT:g}] seconds: {timeout}")
    chosen = absolute.name if name is None else name
    if chosen in ("", ".", "..") or "/" in chosen or "\x00" in chosen or len(chosen) > 255:
        raise ValueError(f"name must be a plain file name: {chosen!r}")
    if len(offsets) > MAX_OFFSETS:
        raise ValueError(f"expected at most {MAX_OFFSETS} offsets, got {len(offsets)}")
    unique = tuple(dict.fromkeys(offsets or (0, size // 2, size - 1)))
    for offset in unique:
        if not 0 <= offset < size:
            raise ValueError(f"offset {offset} is outside [0, {size - 1}]")
    plan = Plan(absolute, chosen, size, _digest(absolute), tuple(template), float(timeout))
    return plan, tuple((offset, _byte_at(absolute, offset)) for offset in unique)


def _argv(template: Sequence[str], expected: Path, actual: Path, work: Path) -> list[str]:
    values = (("{actual}", str(actual)), ("{expected}", str(expected)), ("{workspace}", str(work)))
    argv: list[str] = []
    for token in template:
        rendered = token
        for key, value in values:
            rendered = rendered.replace(key, value)
        argv.append(rendered)
    assert len(argv) == len(template)
    return argv


def _new_row(offset: int, original: int) -> Row:
    replacement = next(value for value in REPLACEMENTS if value != original)
    return {
        "offset": offset, "original_byte": original, "replacement_byte": replacement,
        "baseline": None, "baseline_exit": None, "mutated": None, "mutated_exit": None,
        "stat_preserved": None, "status": "unmeasured", "cause": None, "errno": None,
    }


def _checked(row: Row) -> Row:
    status, cause = row["status"], row["cause"]
    assert status in STATUSES and cause in CAUSES, row
    assert (status == "unmeasured") == (cause is not None), row
    assert row["original_byte"] != row["replacement_byte"], row
    measured = status in MEASURED
    assert not measured or row["baseline"] == "accepted" and row["stat_preserved"] is True, row
    assert (row["mutated"] is not None) == (measured or cause in MUTATED_FAILURES), row
    assert status != "rejects_identical" or row["baseline"] == "rejected", row
    assert row["errno"] is None or cause in STAGE_CAUSES, row
    return row


def _stop(row: Row, cause: str, exc: OSError | None = None) -> Row:
    assert cause in STAGE_CAUSES
    row["cause"] = cause
    if exc is not None:
        row["errno"] = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
    return _checked(row)


def _mutate_stage(plan: Plan, row: Row, actual: Path, ops: Ops) -> Row | None:
    try:
        stamp = ops.stamp(actual)
        intact = stamp[0] == plan.size and ops.digest(actual) == plan.sha256
    except OSError as exc:
        return _stop(row, "actual_modified", exc)
    if not intact:
        return _stop(row, "actual_modified")
    try:
        ops.mutate(actual, row["offset"], row["replacement_byte"], stamp)
        after = ops.stamp(actual)
        changed = ops.digest(actual) != plan.sha256
    except OSError as exc:
        return _stop(row, "mutate_failed", exc)
    if not changed:
        return _stop(row, "mutate_failed")
    row["stat_preserved"] = after == stamp
    return None if row["stat_preserved"] else _stop(row, "stat_not_preserved")


def probe_offset(plan: Plan, offset: int, original: int, base: Path, ops: Ops) -> Row:
    assert 0 <= offset < plan.size and 0 <= original <= 255 and base.is_absolute()
    row = _new_row(offset, original)
    work, expected = base / "work", base / "expected" / plan.name
    actual = work / plan.name
    try:
        work.mkdir(parents=True)
        expected.parent.mkdir()
        ops.copy(plan.source, expected)
        ops.copy(plan.source, actual)
    except OSError as exc:
        return _stop(row, "copy_failed", exc)
    argv = _argv(plan.template, expected, actual, work)
    row["baseline"], row["baseline_exit"] = ops.run(argv, work, plan.timeout)
    if row["baseline"] != "accepted":
        row["status"], row["cause"] = BASELINE_OUTCOMES[row["baseline"]]
        return _checked(row)
    stopped = _mutate_stage(plan, row, actual, ops)
    if stopped is not None:
        return stopped
    row["mutated"], row["mutated_exit"] = ops.run(argv, work, plan.timeout)
    row["status"], row["cause"] = MUTATED_OUTCOMES[row["mutated"]]
    return _checked(row)


def build_report(
    source: Path, template: Sequence[str], *, name: str | None = None,
    offsets: Sequence[int] = (), timeout: float = DEFAULT_TIMEOUT, scratch: Path | None = None,
    ops: Ops = REAL_OPS,
) -> dict[str, Any]:
    plan, positions = _plan(source, template, name, offsets, timeout)
    parent = (Path(tempfile.gettempdir()) if scratch is None else scratch).absolute()
    if not parent.is_dir():
        raise ValueError(f"scratch is not a directory: {parent}")
    rows: list[Row] = []
    with tempfile.TemporaryDirectory(
        prefix=SCRATCH_PREFIX, dir=parent, ignore_cleanup_errors=True
    ) as raw:
        for index, (offset, original) in enumerate(positions):
            rows.append(probe_offset(plan, offset, original, Path(raw) / f"probe-{index}", ops))
    assert len(rows) == len(positions)
    findings = sum(row["status"] in FINDINGS for row in rows)
    unmeasured = sum(row["status"] == "unmeasured" for row in rows)
    try:
        unchanged = _digest(plan.source) == plan.sha256
    except OSError:
        unchanged = False
    return {
        "schema": SCHEMA, "expected": str(plan.source), "name": plan.name, "size": plan.size,
        "sha256": plan.sha256, "verifier": list(plan.template), "timeout_seconds": plan.timeout,
        "probes": rows, "finding_count": findings, "unmeasured_count": unmeasured,
        "source_unchanged": unchanged, "ok": findings == 0 and unmeasured == 0 and unchanged,
    }


def format_text(report: Mapping[str, Any]) -> str:
    verdict = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Verifier equal-stat bytes probe: expected={ascii(report['expected'])} "
        f"size={report['size']} probes={len(report['probes'])} "
        f"findings={report['finding_count']} unmeasured={report['unmeasured_count']} "
        f"source_unchanged={report['source_unchanged']} {verdict}"
    ]
    for row in report["probes"]:
        lines.append(
            f"offset={row['offset']} 0x{row['original_byte']:02x}->0x{row['replacement_byte']:02x}"
            f": {row['status']} cause={row['cause'] or '-'} errno={row['errno'] or '-'} "
            f"baseline={row['baseline'] or '-'}/{row['baseline_exit']} "
            f"mutated={row['mutated'] or '-'}/{row['mutated_exit']} "
            f"stat_preserved={row['stat_preserved']}"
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
        args.expected, shlex.split(args.verifier), name=args.name, offsets=args.offsets or (),
        timeout=args.timeout, scratch=args.scratch, ops=ops,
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


def _fake_cached(expected: Path, actual: Path, cwd: Path) -> bool:
    cache, key = cwd.parent / "cache.json", list(_stamp(actual))
    stored = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {"key": None}
    if stored["key"] != key:
        stored = {"key": key, "accepted": expected.read_bytes() == actual.read_bytes()}
        cache.write_text(json.dumps(stored), encoding="utf-8")
    return stored["accepted"] is True


def _fake_verdict(kind: str, expected: Path, actual: Path, cwd: Path) -> bool:
    if kind in ("always", "never"):
        return kind == "always"
    if kind == "toucher":
        with actual.open("ab") as handle:
            handle.write(b"!")
        return True
    if kind == "shallow":
        return _stamp(expected) == _stamp(actual)
    if kind == "cached":
        return _fake_cached(expected, actual, cwd)
    assert kind in ("exact", "head"), kind
    limit = DST_HEAD if kind == "head" else None
    return expected.read_bytes()[:limit] == actual.read_bytes()[:limit]


class _FakeWorld:
    def __init__(self, kind: str, fault: str) -> None:
        assert kind in DST_KINDS and fault in DST_FAULTS
        self.kind, self.fault = kind, fault
        self.runs: dict[Path, int] = {}

    def ops(self) -> Ops:
        return Ops(self.copy, self.run, _stamp, _digest, self.mutate)

    def copy(self, source: Path, target: Path) -> None:
        if self.fault == "copy_denied":
            raise PermissionError(errno.EACCES, "Permission denied", str(target))
        _copy(source, target)

    def mutate(self, path: Path, offset: int, value: int, stamp: Stamp) -> None:
        if self.fault == "mutate_denied":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        _mutate(path, offset, value, stamp)
        if self.fault == "coarse_clock":
            os.utime(path, ns=(stamp[1], stamp[1] + 1_000_000_000))

    def run(self, argv: Sequence[str], cwd: Path, timeout: float) -> Verdict:
        assert argv[0] == self.kind and len(argv) == 3 and timeout == DST_TIMEOUT
        count = self.runs.get(cwd, 0) + 1
        assert count <= 2
        self.runs[cwd] = count
        if self.kind in DST_FAILURES:
            return DST_FAILURES[self.kind]
        if self.fault == "mutated_timeout" and count == 2:
            return "timeout", None
        accepted = _fake_verdict(self.kind, Path(argv[1]), Path(argv[2]), cwd)
        return ("accepted", 0) if accepted else ("rejected", 1)


def _dst_expected(kind: str, fault: str, offset: int) -> tuple[str, str | None, int]:
    if fault == "copy_denied":
        return "unmeasured", "copy_failed", 0
    if kind in DST_FAILURES:
        return "unmeasured", "baseline_" + DST_FAILURES[kind][0], 1
    if kind == "never":
        return "rejects_identical", None, 1
    if kind == "toucher":
        return "unmeasured", "actual_modified", 1
    if fault in DST_FAULT_CAUSES:
        return "unmeasured", DST_FAULT_CAUSES[fault], 2 if fault == "mutated_timeout" else 1
    if kind == "exact" or kind == "head" and offset < DST_HEAD:
        return "rejects_change", None, 2
    return "accepts_change", None, 2


def _dst_check(
    report: Mapping[str, Any], world: _FakeWorld, offsets: Sequence[int], size: int
) -> None:
    rows = report["probes"]
    assert [row["offset"] for row in rows] == list(dict.fromkeys(offsets or (0, size // 2, size - 1)))
    runs = 0
    for row in rows:
        status, cause, count = _dst_expected(world.kind, world.fault, row["offset"])
        assert (row["status"], row["cause"]) == (status, cause), (world.kind, world.fault, row)
        runs += count
        preserved = True if status in MEASURED or cause == "mutated_timeout" else None
        preserved = False if cause == "stat_not_preserved" else preserved
        assert row["stat_preserved"] is preserved, row
        assert (row["errno"] == "EACCES") == (cause in ("copy_failed", "mutate_failed")), row
    assert sum(world.runs.values()) == runs
    findings = sum(row["status"] in FINDINGS for row in rows)
    assert report["finding_count"] == findings and report["source_unchanged"] is True
    assert report["ok"] == all(row["status"] == "rejects_change" for row in rows)


def _dst_seed(root: Path, seed: int) -> set[str]:
    rng = random.Random(seed)
    seen: set[str] = set()
    for step in range(DST_STEPS):
        kind, fault = DST_KINDS[(seed + step) % len(DST_KINDS)], rng.choice(DST_FAULTS)
        size = rng.randint(1, 48)
        source = root / f"seed-{seed}" / f"step-{step}" / "expected.bin"
        source.parent.mkdir(parents=True)
        source.write_bytes(bytes(rng.randrange(256) for _ in range(size)))
        os.utime(source, ns=(DST_MTIME_NS, DST_MTIME_NS))
        offsets = tuple(rng.randrange(size) for _ in range(rng.randint(0, 3)))
        renders: list[str] = []
        for attempt in range(2):
            scratch = source.parent / f"scratch-{attempt}"
            scratch.mkdir()
            world = _FakeWorld(kind, fault)
            report = build_report(source, (kind, "{expected}", "{actual}"), offsets=offsets,
                                  timeout=DST_TIMEOUT, scratch=scratch, ops=world.ops())
            _dst_check(report, world, offsets, size)
            assert not any(scratch.iterdir())
            renders.append(canon(report))
        assert renders[0] == renders[1]
        seen.update((kind, fault))
    return seen


def _script(code: str) -> list[str]:
    return [sys.executable, "-I", "-S", "-c", code, "{expected}", "{actual}"]


def _dst_real(root: Path) -> Path:
    source, scratch = root / "real" / "expected.txt", root / "real" / "scratch"
    scratch.mkdir(parents=True)
    data = b"alpha beta\ngamma delta\n"
    source.write_bytes(data)
    os.utime(source, ns=(DST_MTIME_NS, DST_MTIME_NS))
    cases = (
        (_script(EXACT_CODE), DST_TIMEOUT, ("rejects_change", None)),
        (_script(SHALLOW_CODE), DST_TIMEOUT, ("accepts_change", None)),
        (_script(CRASH_CODE), DST_TIMEOUT, ("unmeasured", "baseline_crashed")),
        (_script(SLEEP_CODE), 0.25, ("unmeasured", "baseline_timeout")),
        ([str(root / "missing-verifier")], DST_TIMEOUT, ("unmeasured", "baseline_launch_error")),
    )
    for template, timeout, expected in cases:
        report = build_report(source, template, offsets=(5,), timeout=timeout, scratch=scratch)
        row = report["probes"][0]
        assert (row["status"], row["cause"]) == expected, row
        assert report["source_unchanged"] and not any(scratch.iterdir())
        assert report["ok"] == (expected[0] == "rejects_change")
    writer = [sys.executable, "-I", "-S", "-c", APPEND_CODE, str(source)]
    report = build_report(source, writer, offsets=(0,), timeout=DST_TIMEOUT, scratch=scratch)
    assert report["source_unchanged"] is False and not report["ok"]
    source.write_bytes(data)
    os.utime(source, ns=(DST_MTIME_NS, DST_MTIME_NS))
    return source


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, source: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--verifier" in output and "--strict" in output and errors == ""
    empty = root / "empty.txt"
    empty.write_bytes(b"")
    exact = ("--verifier", shlex.join(_script(EXACT_CODE)))
    base = ("--expected", str(source), *exact)
    size = str(source.stat().st_size)
    invalid = (
        exact, ("--expected", str(source)), ("--expected", str(source), "--verifier", ""),
        ("--expected", str(source), "--verifier", "'unclosed"), (*base, "--offset", "-1"),
        (*base, "--offset", "x"), (*base, "--offset", size), (*base, "--timeout", "0"),
        (*base, "--timeout", "nan"), (*base, "--timeout", "inf"), (*base, "--name", "a/b"),
        (*base, "--name", ".."), ("--expected", str(root), *exact),
        ("--expected", str(empty), *exact), (*base, "--scratch", str(root / "missing")),
        (*base, *(["--offset", "0"] * (MAX_OFFSETS + 1))),
    )
    for argv in invalid:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    args = build_parser().parse_args(base)
    assert args.offsets is None and args.timeout == DEFAULT_TIMEOUT and args.name is None
    assert args.out is None and args.scratch is None and not args.strict and not args.json
    scratch = root / "real" / "scratch"
    base = (*base, "--scratch", str(scratch))
    code, output, errors = _capture(lambda: main((*base, "--json", "--offset", "3", "--offset", "3")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n" and report["ok"]
    assert [row["offset"] for row in report["probes"]] == [3]
    target = root / "nested" / "report.json"
    argv = (*base, "--json", "--strict", "--offset", "1", "--out", str(target))
    code, output, errors = _capture(lambda: main(argv))
    assert code == 0 and output == "" and errors == ""
    written = target.read_text(encoding="utf-8")
    assert written == canon(json.loads(written)) + "\n"
    argv = (*base, "--strict", "--offset", "2", "--name", "result.bin")
    code, output, errors = _capture(lambda: main(argv))
    assert code == 0 and errors == "" and output.startswith("Verifier equal-stat bytes probe")
    assert "PASS" in output and "rejects_change" in output
    fake = ("--expected", str(source), "--verifier", "shallow {expected} {actual}",
            "--timeout", str(DST_TIMEOUT), "--scratch", str(scratch))
    for flags, expected in (((), 0), (("--strict",), 1), (("--strict", "--json"), 1)):
        args = build_parser().parse_args((*fake, *flags))
        world = _FakeWorld("shallow", "none")
        code, output, errors = _capture(lambda args=args, world=world: _execute(args, world.ops()))
        assert code == expected and errors == "" and "accepts_change" in output
        assert sum(world.runs.values()) == 6 and not any(scratch.iterdir())


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-equal-stat-dst-", dir=root) as raw:
        scratch = Path(raw).absolute()
        seen: set[str] = set()
        for seed in DST_SEEDS:
            seen.update(_dst_seed(scratch / "sim", seed))
        missing = {*DST_KINDS, *DST_FAULTS} - seen
        assert not missing, sorted(missing)
        source = _dst_real(scratch)
        _dst_cli(scratch, source)


if __name__ == "__main__":
    raise SystemExit(main())
