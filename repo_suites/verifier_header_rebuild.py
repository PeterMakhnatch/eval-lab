from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import TypedDict

from .make_target_shadow import TARGET_NAME
from .rt_common import canon

MAX_SOURCE_ENTRIES = 20_000
MAX_SOURCE_BYTES = 256 << 20
MAX_SOURCE_DEPTH = 64
MAX_HEADER_BYTES = 8 << 20
MAX_ARGS = 32


class Report(TypedDict):
    schema: int
    header: str
    target: str
    binary: str
    baseline: str | None
    incremental: str | None
    clean: str | None
    status: str
    error: str | None
    ok: bool


@dataclass(frozen=True)
class Probe:
    header: str
    target: str
    replacement: Path
    binary: str
    clean_target: str | None
    args: tuple[str, ...]
    timeout: float


def copy_source(source: Path, destination: Path) -> None:
    if not stat.S_ISDIR(source.lstat().st_mode):
        raise ValueError("source must be a real directory")
    source = source.resolve(strict=True)
    resolved_destination = destination.resolve(strict=False)
    if resolved_destination.is_relative_to(source):
        raise ValueError("destination must be outside source")
    destination.mkdir(parents=True, exist_ok=False)
    stack = [(source, destination, 0)]
    directories = [(source, destination)]
    entries = 0
    total_bytes = 0
    while stack:
        source_dir, destination_dir, depth = stack.pop()
        with os.scandir(source_dir) as children:
            for entry in children:
                if entry.name == ".git":
                    continue
                entries += 1
                if entries > MAX_SOURCE_ENTRIES:
                    raise ValueError("source entry limit exceeded")
                child_depth = depth + 1
                if child_depth > MAX_SOURCE_DEPTH:
                    raise ValueError("source depth limit exceeded")
                entry_stat = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(entry_stat.st_mode):
                    raise ValueError(f"symlink not allowed: {Path(entry.path).relative_to(source)}")
                source_child = Path(entry.path)
                destination_child = destination_dir / entry.name
                if stat.S_ISDIR(entry_stat.st_mode):
                    destination_child.mkdir()
                    directories.append((source_child, destination_child))
                    stack.append((source_child, destination_child, child_depth))
                elif stat.S_ISREG(entry_stat.st_mode):
                    total_bytes += entry_stat.st_size
                    if total_bytes > MAX_SOURCE_BYTES:
                        raise ValueError("source byte limit exceeded")
                    shutil.copy2(source_child, destination_child, follow_symlinks=False)
                else:
                    raise ValueError(f"special file not allowed: {source_child.relative_to(source)}")
    for source_dir, destination_dir in reversed(directories):
        shutil.copystat(source_dir, destination_dir, follow_symlinks=False)


def run_command(argv: Sequence[str], cwd: Path, timeout: float) -> int:
    assert 0 < len(argv) <= MAX_ARGS + 1 and 0 < timeout <= 300
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(cwd),
        "LC_ALL": "C",
    }
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        raise ValueError(f"{argv[0]} timed out after {timeout:g}s") from exc


def _relative_name(value: str) -> str:
    if len(value) > 256 or not TARGET_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a workspace-relative name such as build/check")
    return value


def _timeout(value: str) -> float:
    seconds = float(value)
    if not 0 < seconds <= 300:
        raise argparse.ArgumentTypeError("expected a timeout in (0, 300] seconds")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_header_rebuild",
        description=("Build a Make verifier, change one header, and compare its incremental verdict "
                     "with a fresh build. Use trusted build recipes and a deterministic, side-effect-free "
                     "verifier: they execute locally, not in a sandbox."),
    )
    parser.add_argument("workspace", type=Path, help="source tree without build products, links, or special files; .git is skipped")
    parser.add_argument("--header", required=True, type=_relative_name, help="header inside the workspace")
    parser.add_argument("--replacement", required=True, type=Path, help="file containing the new header bytes")
    parser.add_argument("--target", required=True, type=_relative_name,
                        help="Make goal that builds the verifier (also the default binary path)")
    parser.add_argument("--binary", type=_relative_name, help="executable path if different from the Make goal (0=pass, 1=fail)")
    parser.add_argument("--clean-target", type=_relative_name,
                        help="Make target that removes all build products before the source snapshot")
    parser.add_argument("--arg", action="append", default=[], help="verifier argument (repeatable)")
    parser.add_argument("--timeout", type=_timeout, default=10.0, help="seconds per command (default: 10)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for a mismatch or incomplete probe")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _header_bytes(path: Path) -> bytes:
    if not _regular(path):
        raise ValueError(f"{path.name} is not a regular header file")
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > MAX_HEADER_BYTES:
            raise ValueError("header size limit exceeded")
        data = stream.read(size + 1)
    if len(data) != size:
        raise ValueError("header size changed during inspection")
    return data


def _change_header(path: Path, original: bytes, replacement: bytes, stamp: int) -> None:
    if _header_bytes(path) != original:
        raise ValueError("the build or verifier modified the baseline header")
    mode = stat.S_IMODE(path.stat().st_mode)
    if not mode & stat.S_IWUSR:
        path.chmod(mode | stat.S_IWUSR)
    path.write_bytes(replacement)
    if not mode & stat.S_IWUSR:
        path.chmod(mode)
    os.utime(path, ns=(stamp, stamp))


def _make(work: Path, target: str, timeout: float) -> None:
    code = run_command(("make", target), work, timeout)
    if code != 0:
        raise ValueError(f"make {target} exited {code}")


def _measure(work: Path, probe: Probe, expected_header: bytes) -> str:
    _make(work, probe.target, probe.timeout)
    if not _regular(work / probe.binary):
        raise ValueError(f"the build did not produce a regular file at {probe.binary}")
    if _header_bytes(work / probe.header) != expected_header:
        raise ValueError("the build modified the probe header")
    code = run_command((f"./{probe.binary}", *probe.args), work, probe.timeout)
    if code not in (0, 1):
        raise ValueError(f"verifier exited {code}; expected 0 (pass) or 1 (fail)")
    return "pass" if code == 0 else "fail"


def _classify(baseline: str, incremental: str, clean: str) -> str:
    assert {baseline, incremental, clean} <= {"pass", "fail"}
    if baseline == clean:
        return "no-verdict-change" if incremental == clean else "incremental-mismatch"
    return "stale" if incremental == baseline else "rebuilt"


def build_report(workspace: Path, probe: Probe) -> Report:
    report: Report = {"schema": 1, "target": probe.target, "binary": probe.binary, "header": probe.header,
                      "baseline": None, "incremental": None, "clean": None,
                      "ok": False, "status": "unmeasured", "error": None}
    phase = "prepare"
    try:
        replacement = _header_bytes(probe.replacement)
        with tempfile.TemporaryDirectory(prefix="rs-header-rebuild-") as temp:
            snapshot, work = Path(temp) / "source", Path(temp) / "build"
            copy_source(workspace, snapshot)
            if probe.clean_target is not None:
                _make(snapshot, probe.clean_target, probe.timeout)
            if os.path.lexists(snapshot / probe.binary):
                raise ValueError("source contains the verifier binary; supply a clean source or --clean-target")
            original = _header_bytes(snapshot / probe.header)
            if original == replacement:
                raise ValueError("replacement does not change the header bytes")
            copy_source(snapshot, work)
            phase = "baseline"
            baseline = report["baseline"] = _measure(work, probe, original)
            phase = "incremental"
            header = work / probe.header
            built_ns = (work / probe.binary).stat().st_mtime_ns
            stamp = max(time.time_ns(), built_ns + 1, header.stat().st_mtime_ns + 1)
            _change_header(header, original, replacement, stamp)
            if header.stat().st_mtime_ns <= built_ns:
                raise ValueError("filesystem could not date the changed header after the baseline target")
            incremental = report["incremental"] = _measure(work, probe, replacement)
            phase = "clean"
            shutil.rmtree(work)
            snapshot.rename(work)
            _change_header(work / probe.header, original, replacement, stamp)
            clean = report["clean"] = _measure(work, probe, replacement)
        report["status"] = _classify(baseline, incremental, clean)
        report["ok"] = report["status"] in ("rebuilt", "no-verdict-change")
    except (OSError, ValueError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        report["error"] = f"{phase}: {reason}"
    return report


def format_text(report: Report) -> str:
    lines = [f"target={report['target']} binary={report['binary']} header={report['header']} status={report['status']}",
             f"baseline={report['baseline'] or '-'} incremental={report['incremental'] or '-'} "
             f"clean={report['clean'] or '-'}"]
    if report["error"]:
        lines.append(report["error"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    binary = args.binary or args.target
    if binary == args.header or args.target == args.clean_target:
        parser.error("binary and header must differ, as must the build and clean targets")
    if len(args.arg) > MAX_ARGS or any(len(arg) > 4096 for arg in args.arg):
        parser.error(f"expected at most {MAX_ARGS} verifier arguments of at most 4096 characters each")
    probe = Probe(header=args.header, target=args.target, binary=binary, replacement=args.replacement,
                  clean_target=args.clean_target, args=tuple(args.arg), timeout=args.timeout)
    report = build_report(args.workspace, probe)
    text = (canon(report) if args.json else format_text(report)) + "\n"
    try:
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_invoke(argv: Sequence[str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_script(code: int) -> bytes:
    assert 0 <= code <= 2
    return ("#!/bin/sh\n" '[ "$#" = 2 ] && [ "$1" = "a b" ] && [ "$2" = c ] || exit 73\n'
            f"exit {code}\n").encode()


def _dst_fixture(root: Path, tracked: bool, baseline: int, changed: int, *, direct: bool = False) -> tuple[str, ...]:
    workspace = root / "project"
    workspace.mkdir(exist_ok=True)
    makefile = ("all: check\ncheck: object\n\tcp object check\n\tchmod +x check\n"
                f"object: {'policy.h' if tracked else ''}\n\tcp policy.h object\n"
                "clean:\n\trm -f check object\n")
    (workspace / "Makefile").write_text(makefile, encoding="ascii")
    (workspace / "policy.h").write_bytes(_dst_script(baseline))
    replacement = root / "replacement.h"
    replacement.write_bytes(_dst_script(changed) + b"\n")
    target = ("--target", "check") if direct else ("--target", "all", "--binary", "check")
    return (str(workspace), *target, "--header", "policy.h",
            "--replacement", str(replacement), "--timeout", "3", "--arg", "a b", "--arg", "c")


def _dst_observe(args: Sequence[str], expected_code: int, status: str, verdicts: tuple[str | None, ...]) -> Report:
    code, stdout, stderr = _dst_invoke((*args, "--json"))
    assert code == expected_code and not stderr, (code, stdout, stderr)
    report = json.loads(stdout)
    assert stdout == canon(report) + "\n" and report["status"] == status, report
    assert (report["baseline"], report["incremental"], report["clean"]) == verdicts, report
    assert report["ok"] == (status in ("rebuilt", "no-verdict-change"))
    assert bool(report["error"]) == (status == "unmeasured")
    return report


def _dst_verdicts(root: Path) -> None:
    cases = (
        (False, 0, 1, "stale", ("pass", "pass", "fail")),
        (False, 1, 0, "stale", ("fail", "fail", "pass")),
        (True, 0, 1, "rebuilt", ("pass", "fail", "fail")),
        (True, 1, 0, "rebuilt", ("fail", "pass", "pass")),
        (False, 0, 0, "no-verdict-change", ("pass", "pass", "pass")),
    )
    for tracked, original, changed, status, verdicts in cases:
        args = _dst_fixture(root, tracked, original, changed)
        workspace = Path(args[0])
        header = workspace / "policy.h"
        old_stamp = header.stat().st_mtime_ns
        _dst_observe((*args, "--strict"), int(status == "stale"), status, verdicts)
        assert header.read_bytes() == _dst_script(original) and header.stat().st_mtime_ns == old_stamp
        assert not (workspace / "object").exists() and not (workspace / "check").exists()
    args = _dst_fixture(root, False, 0, 1)
    output = root / "reports" / "result.json"
    report = _dst_observe((*args, "--out", str(output)), 0, "stale", ("pass", "pass", "fail"))
    assert output.read_text(encoding="utf-8") == canon(report) + "\n"
    code, text, errors = _dst_invoke(args)
    assert code == 0 and not errors and "status=stale" in text and "clean=fail" in text


def _dst_faults(root: Path) -> None:
    args = _dst_fixture(root, False, 0, 2)
    report = _dst_observe((*args, "--strict"), 1, "unmeasured", ("pass", "pass", None))
    assert report["error"] and "clean: verifier exited 2" in report["error"]
    args = _dst_fixture(root, True, 0, 1)
    workspace = Path(args[0])
    makefile = workspace / "Makefile"
    good = makefile.read_text(encoding="ascii")
    makefile.write_text(good.replace("cp policy.h object", "test ! -e object && cp policy.h object"))
    report = _dst_observe((*args, "--strict"), 1, "unmeasured", ("pass", None, None))
    assert report["error"] and "incremental: make all exited" in report["error"]
    makefile.write_text(good.replace("cp policy.h object", "if test -e object; then cp bad object; else cp policy.h object; fi"))
    (workspace / "bad").write_bytes(_dst_script(1))
    (root / "replacement.h").write_bytes(_dst_script(0) + b"\n")
    _dst_observe((*args, "--strict"), 1, "incremental-mismatch", ("pass", "fail", "pass"))


def _dst_clean_control(root: Path) -> None:
    args = _dst_fixture(root, False, 1, 0, direct=True)
    workspace = Path(args[0])
    for filename in ("check", "object"):
        (workspace / filename).write_bytes(b"old build product")
    report = _dst_observe((*args, "--strict"), 1, "unmeasured", (None, None, None))
    assert report["error"] and "--clean-target" in report["error"]
    _dst_observe((*args, "--clean-target", "clean", "--strict"), 1, "stale", ("fail", "fail", "pass"))
    for filename in ("check", "object"):
        assert (workspace / filename).read_bytes() == b"old build product"


def _dst_interrupted(root: Path, seed: int) -> None:
    from random import Random
    from unittest.mock import patch

    assert 0 <= seed < 6
    start = Random(seed).randrange(2)
    args = _dst_fixture(root, False, start, 1 - start)
    stamp = 1_700_000_000_000_000_000
    os.utime(Path(args[0]) / "policy.h", ns=(stamp, stamp))
    calls = 0

    def run(argv: Sequence[str], cwd: Path, timeout: float) -> int:
        nonlocal calls
        assert calls <= seed and timeout > 0
        calls += 1
        if calls == seed + 1:
            raise TimeoutError("simulated deadline")
        binary = cwd / "check"
        if argv[0] == "make":
            if not binary.exists():
                binary.write_bytes((cwd / "policy.h").read_bytes())
                os.utime(binary, ns=(stamp, stamp))
            return 0
        return int(binary.read_bytes().strip().endswith(b"exit 1"))

    label = "fail" if start else "pass"
    completed = seed // 2
    expected = (label,) * completed + (None,) * (3 - completed)
    with patch(f"{__name__}.run_command", new=run), patch.object(time, "time_ns", return_value=stamp + 10):
        report = _dst_observe((*args, "--strict"), 1, "unmeasured", expected)
    phase = ("baseline", "incremental", "clean")[completed]
    assert report["error"] == f"{phase}: simulated deadline" and calls == seed + 1


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    code, text, errors = _dst_invoke(("--help",))
    assert code == 0 and not errors and "--replacement" in text
    code, text, errors = _dst_invoke(())
    assert code == 2 and not text and "usage:" in errors
    with tempfile.TemporaryDirectory(prefix="header-dst-", dir=root) as temp:
        scratch = Path(temp)
        _dst_verdicts(scratch)
        _dst_faults(scratch)
        for seed in range(6):
            _dst_interrupted(scratch, seed)
        _dst_clean_control(scratch)


if __name__ == "__main__":
    raise SystemExit(main())
