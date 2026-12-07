from __future__ import annotations

import argparse
import io
import json
import os
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from typing import TypedDict

from .rt_common import GIT, SEED_EMAIL, SEED_NAME, canon, git_env, normalize_claim
from .submodule_checkout_check import GIT_TIMEOUT, _bounded_output, _git_environment

_MAX_ENTRIES = 100_000
_MAX_BYTES = 4 * 1024**3
_MAX_DEPTH = 128
_MAX_PATH = 4096


MAX_LOG_BYTES = 65536
MAX_OUTPUT_BYTES = 256 << 20
MAX_TARGETS = 16
MAX_TIMEOUT = 600


class Build(TypedDict):
    jobs: int
    exit_code: int | None
    error: str | None
    log: str
    truncated: bool


class Report(TypedDict):
    schema: int
    ok: bool
    status: str
    makefile: str | None
    targets: list[str]
    serial: Build
    parallel: Build


def _timeout(raw: str) -> float:
    value = float(raw)
    if not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"expected more than 0 and at most {MAX_TIMEOUT} seconds")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.parallel_build_parity",
        description="Run a trusted verifier with GNU Make -j1 and -j4 in separate clean trees. "
        "In Git, copy tracked working files without .git metadata. Otherwise supply a pristine "
        "source directory. Recipes run locally, not in a sandbox. Each build has a fresh HOME "
        "and TMPDIR; only PATH is inherited.",
        epilog=f"Logs combine stdout and stderr. Each report retains the final {MAX_LOG_BYTES} "
        "bytes per build. A parallel-only failure means -j1 exited 0 and -j4 exited nonzero.",
    )
    parser.add_argument("workspace", type=Path, help="directory containing the verifier build")
    parser.add_argument("--makefile", metavar="PATH", help="makefile relative to the workspace")
    parser.add_argument("--target", action="append", default=[], help="repeatable goal (default: Make's default goal)")
    parser.add_argument("--make", default="make", metavar="EXE", help="GNU Make executable")
    parser.add_argument("--timeout", type=_timeout, default=60.0, help="seconds per build (default: 60)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON including both build logs")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless both builds pass")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _charge(budget: list[int], st: os.stat_result) -> None:
    budget[0] += 1
    if stat.S_ISREG(st.st_mode):
        budget[1] += st.st_size
    if budget[0] > _MAX_ENTRIES or budget[1] > _MAX_BYTES:
        raise ValueError("source exceeds copy bounds")


def _copy_entry(source: Path, dest: Path, st: os.stat_result, budget: list[int],
                links: list[tuple[Path, Path]]) -> None:
    _charge(budget, st)
    if stat.S_ISREG(st.st_mode):
        shutil.copy2(source, dest, follow_symlinks=False)
    elif stat.S_ISLNK(st.st_mode):
        os.symlink(os.readlink(source), dest)
        shutil.copystat(source, dest, follow_symlinks=False)
        links.append((source, dest))
    else:
        raise ValueError(f"unsupported file type: {source}")


def _check_links(links: list[tuple[Path, Path]], source: Path, serial: Path, parallel: Path) -> None:
    for original, copied in links:
        if os.path.isabs(os.readlink(copied)):
            raise ValueError(f"absolute symlink is unsupported: {original}")
        twin = parallel / copied.relative_to(serial)
        for path, root in ((original, source), (copied, serial), (twin, parallel)):
            try:
                target = path.resolve(strict=False)
            except RuntimeError as exc:
                raise ValueError(f"cyclic symlink: {path}") from exc
            if not target.is_relative_to(root):
                raise ValueError(f"symlink escapes its tree: {path}")


def _plain_copy(source: Path, serial: Path) -> list[tuple[Path, Path]]:
    budget, links = [0, 0], []
    _charge(budget, source.stat())
    serial.mkdir()
    stack = [(source, serial, os.scandir(source))]
    try:
        while stack:
            src, dst, entries = stack[-1]
            entry = next(entries, None)
            if entry is None:
                entries.close()
                stack.pop()
                shutil.copystat(src, dst)
                continue
            if entry.name == ".git":
                continue
            path, target = Path(entry.path), dst / entry.name
            st = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                _charge(budget, st)
                if len(stack) >= _MAX_DEPTH:
                    raise ValueError("source exceeds depth bound")
                target.mkdir()
                stack.append((path, target, os.scandir(path)))
            else:
                _copy_entry(path, target, st, budget, links)
    finally:
        for _, _, entries in stack:
            entries.close()
    return links


def _relative(raw: bytes) -> Path:
    rel = Path(os.fsdecode(raw))
    if (not rel.parts or rel.is_absolute() or ".." in rel.parts
            or len(rel.parts) > _MAX_DEPTH or len(raw) > _MAX_PATH):
        raise ValueError(f"unsafe Git path: {raw!r}")
    return rel


def _git_copy(source: Path, serial: Path) -> list[tuple[Path, Path]]:
    argv = [*GIT, "-c", "core.fsmonitor=false", "ls-files", "-z", "--cached",
            "--deduplicate", "--", "."]
    with subprocess.Popen(
        argv, cwd=source, env=_git_environment(), start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        code, output, errors = _bounded_output(process, GIT_TIMEOUT)
    if code:
        raise ValueError(f"git ls-files failed: {errors[-1024:].decode(errors='replace').strip()}")
    if output.count(b"\0") > _MAX_ENTRIES or (output and not output.endswith(b"\0")):
        raise ValueError("invalid or excessive Git path output")
    budget, links, dirs = [0, 0], [], {serial}
    _charge(budget, source.stat())
    serial.mkdir()
    names = output.split(b"\0")
    names.pop()
    for raw in names:
        rel = _relative(raw)
        src, dst = source / rel, serial / rel
        try:
            st = src.lstat()
        except FileNotFoundError:
            continue
        parent, added = dst.parent, []
        while parent not in dirs:
            added.append(parent)
            parent = parent.parent
        for directory in added:
            directory_stat = (source / directory.relative_to(serial)).lstat()
            if not stat.S_ISDIR(directory_stat.st_mode):
                raise ValueError(f"unsupported directory link: {directory}")
            _charge(budget, directory_stat)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dirs.update(added)
        _copy_entry(src, dst, st, budget, links)
    for dest in sorted(dirs, key=lambda path: len(path.parts), reverse=True):
        shutil.copystat(source / dest.relative_to(serial), dest)
    return links


def _prepare_trees(source: Path, serial: Path, parallel: Path) -> None:
    assert source.is_absolute() and source.is_dir()
    assert serial.is_absolute() and parallel.is_absolute() and serial.parent != parallel.parent
    assert not os.path.lexists(serial) and not os.path.lexists(parallel)
    assert not serial.is_relative_to(source) and not parallel.is_relative_to(source)
    if any(os.path.lexists(parent / ".git") for parent in (source, *source.parents)):
        links = _git_copy(source, serial)
    else:
        links = _plain_copy(source, serial)
    shutil.copytree(serial, parallel, symlinks=True)
    _check_links(links, source, serial, parallel)


def _collect(process: subprocess.Popen[bytes], row: Build, deadline: float) -> None:
    assert process.stdout is not None
    tail = bytearray()
    size = 0
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while size <= MAX_OUTPUT_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                row["error"] = "build timeout"
                break
            chunk = os.read(process.stdout.fileno(), MAX_LOG_BYTES)
            if not chunk:
                try:
                    code = process.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    row["error"] = "build timeout"
                else:
                    row["exit_code"] = code
                    if code < 0:
                        row["error"] = f"make terminated by signal {-code}"
                break
            size += len(chunk)
            tail.extend(chunk)
            if len(tail) >= 2 * MAX_LOG_BYTES:
                del tail[:-MAX_LOG_BYTES]
        else:
            row["error"] = "build output limit exceeded"
    row["truncated"] = size > MAX_LOG_BYTES
    if row["truncated"]:
        del tail[:-MAX_LOG_BYTES]
    row["log"] = tail.decode("utf-8", errors="replace")


def _build(tree: Path, make: str, args: tuple[str, ...], jobs: int, timeout: float) -> Build:
    assert tree.is_dir() and jobs in (1, 4) and 0 < timeout <= MAX_TIMEOUT
    home, tmp = tree.parent / "home", tree.parent / "tmp"
    home.mkdir()
    tmp.mkdir()
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C", "HOME": str(home), "TMPDIR": str(tmp)}
    row: Build = {"jobs": jobs, "exit_code": None, "log": "", "error": None, "truncated": False}
    try:
        process = subprocess.Popen(
            [make, f"-j{jobs}", *args], cwd=tree, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
    except OSError as exc:
        row["error"] = f"cannot start {make}: {exc.strerror}"
        return row
    with process:
        try:
            _collect(process, row, time.monotonic() + timeout)
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
    return row


def _status(serial: Build, parallel: Build) -> str:
    if serial["error"] or parallel["error"]:
        return "unmeasured"
    assert serial["exit_code"] is not None and parallel["exit_code"] is not None
    if serial["exit_code"] == 0:
        return "pass" if parallel["exit_code"] == 0 else "parallel_only_failure"
    return "serial_only_failure" if parallel["exit_code"] == 0 else "both_failed"


def build_report(
    workspace: Path, targets: Sequence[str] = (), *, makefile: str | None = None,
    make: str = "make", timeout: float = 60.0,
) -> Report:
    source = workspace.resolve(strict=True)
    if not source.is_dir():
        raise ValueError(f"not a workspace directory: {workspace}")
    if not make or not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError("expected a make executable and a valid build timeout")
    if makefile is not None and not normalize_claim(Path(makefile).as_posix()):
        raise ValueError(f"expected a makefile path relative to the workspace: {makefile!r}")
    if len(targets) > MAX_TARGETS:
        raise ValueError(f"expected at most {MAX_TARGETS} targets")
    for target in targets:
        if not normalize_claim(Path(target).as_posix()) or target.startswith("-") or "=" in target:
            raise ValueError(f"invalid Make target: {target!r}")
    executable = str(Path(make).resolve()) if os.sep in make else make
    flags = ("-f", makefile) if makefile is not None else ()
    args = (*flags, "--", *targets)
    with tempfile.TemporaryDirectory(prefix="rs-build-parity-") as temporary:
        root = Path(temporary).resolve()
        if root.is_relative_to(source):
            raise ValueError("temporary directory must be outside the workspace")
        serial_tree, parallel_tree = root / "serial" / "tree", root / "parallel" / "tree"
        serial_tree.parent.mkdir()
        parallel_tree.parent.mkdir()
        _prepare_trees(source, serial_tree, parallel_tree)
        if makefile is not None and not (serial_tree / makefile).is_file():
            raise ValueError(f"makefile is missing from the clean tree: {makefile!r}")
        serial = _build(serial_tree, executable, args, 1, timeout)
        parallel = _build(parallel_tree, executable, args, 4, timeout)
    status = _status(serial, parallel)
    return {"schema": 1, "ok": status == "pass", "status": status, "targets": list(targets),
            "makefile": makefile, "serial": serial, "parallel": parallel}


def format_text(report: Report) -> str:
    goals = ", ".join(report["targets"]) or "(default goal)"
    lines = [f"Make build parity: {report['status']}", f"Targets: {goals}"]
    if report["makefile"] is not None:
        lines.append(f"Makefile: {report['makefile']}")
    for row in (report["serial"], report["parallel"]):
        lines.append(f"make -j{row['jobs']}: exit={row['exit_code']}")
        if row["error"]:
            lines.append(str(row["error"]))
        if row["exit_code"] != 0:
            if row["truncated"]:
                lines.append(f"[showing final {MAX_LOG_BYTES} log bytes]")
            lines.append(row["log"].rstrip("\n") or "[empty build log]")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.workspace, args.target, makefile=args.makefile, make=args.make, timeout=args.timeout)
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(text)
    return int(args.strict and not report["ok"])


def _dst_makefile(serial: int, parallel: int) -> str:
    return f"""all:
\t@case \"$(MAKEFLAGS)\" in *-j4*) mode=parallel; code={parallel} ;; *) mode=serial; code={serial} ;; esac; \\
\t test ! -e built.txt || exit 91; \\
\t echo \"$$mode stdout CURDIR=$(CURDIR)\"; echo \"$$mode stderr\" >&2; \\
\t printf '%s\\n' \"$$mode\" > built.txt; exit \"$$code\"
"""


def _dst_fixture(root: Path, name: str, serial: int, parallel: int, makefile: str = "Makefile") -> Path:
    source = root / name
    source.mkdir()
    (source / makefile).write_text(_dst_makefile(serial, parallel), encoding="utf-8")
    return source


def _dst_git(tracked: Path) -> None:
    env = git_env(SEED_NAME, SEED_EMAIL)
    inputs = (".gitignore", "build.mk", "parallel/Makefile", "serial/Makefile", "common/Makefile", "oversize/Makefile")
    for args in (("init", "--quiet"), ("add", "--", *inputs)):
        subprocess.run([*GIT, "-C", str(tracked), *args], env=env, check=True,
                       capture_output=True, text=True, timeout=10)


def _dst_oversize(root: Path) -> Path:
    source = root / "oversize"
    source.mkdir()
    (source / "Makefile").write_text("""all:
\t@case \"$(MAKEFLAGS)\" in *-j4*) \\
\t echo DISCARDED-BEGINNING; \\
\t printf '%070000d' 0; \\
\t echo; echo \"parallel stdout\"; echo \"parallel stderr failure-at-end\" >&2; exit 17 ;; \\
\t *) echo \"serial stdout\"; echo \"serial stderr\" >&2 ;; esac
""", encoding="utf-8")
    return source


def _dst_files(tree: Path) -> tuple[tuple[str, bytes | None], ...]:
    entries = sorted(tree.iterdir())
    assert len(entries) <= 8
    return tuple((path.name, path.read_bytes() if path.is_file() else None) for path in entries)


def _dst_call(argv: tuple[str, ...]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
    assert type(code) is int
    return code, output.getvalue(), errors.getvalue()


def _dst_json(source: Path, *args: str) -> tuple[int, dict, str]:
    code, output, errors = _dst_call((str(source), "--json", *args))
    assert errors == ""
    return code, json.loads(output), output


def _dst_report(report: dict, status: str, serial_code: int, parallel_code: int) -> None:
    assert report["status"] == status and report["ok"] == (status == "pass")
    for name, jobs, expected in (("serial", 1, serial_code), ("parallel", 4, parallel_code)):
        run = report[name]
        assert run["jobs"] == jobs and run["exit_code"] == expected
        assert run["error"] is None and run["truncated"] is False
        assert f"{name} stdout" in run["log"] and f"{name} stderr" in run["log"]


def _dst_curdir(run: dict, name: str) -> Path:
    marker = f"{name} stdout CURDIR="
    lines = [line for line in run["log"].splitlines() if marker in line]
    assert len(lines) == 1
    return Path(lines[0].split("CURDIR=", 1)[1])


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(dir=root) as raw,
          tempfile.TemporaryDirectory() as plain_raw):
        work = Path(raw)
        tracked = _dst_fixture(work, "tracked", 0, 0, "build.mk")
        (tracked / ".gitignore").write_text("/built.txt\n", encoding="utf-8")
        (tracked / "built.txt").write_text("stale\n", encoding="utf-8")
        plain = _dst_fixture(Path(plain_raw), "plain", 0, 0)
        parallel = _dst_fixture(tracked, "parallel", 0, 17)
        serial = _dst_fixture(tracked, "serial", 19, 0)
        common = _dst_fixture(tracked, "common", 23, 23)
        oversize = _dst_oversize(tracked)
        _dst_git(tracked)
        sources = (tracked, plain, parallel, serial, common, oversize)
        before = {source: _dst_files(source) for source in sources}
        destination = work / "report.json"
        code, report, output = _dst_json(plain, "--strict", "--target", "all", "--out", str(destination))
        assert code == 0 and output == destination.read_text(encoding="utf-8")
        _dst_report(report, "pass", 0, 0)
        build_dirs = (_dst_curdir(report["serial"], "serial"), _dst_curdir(report["parallel"], "parallel"))
        assert build_dirs[0] != build_dirs[1] and plain not in build_dirs
        assert all(not path.exists() for path in build_dirs)
        code, report, _ = _dst_json(tracked, "--strict", "--makefile", "build.mk")
        assert code == 0
        _dst_report(report, "pass", 0, 0)
        code, output, errors = _dst_call((str(parallel), "--strict"))
        assert code == 1 and errors == "" and "parallel_only_failure" in output
        assert "parallel stdout" in output and "parallel stderr" in output
        for source, status, a, b in ((parallel, "parallel_only_failure", 0, 2),
                                     (serial, "serial_only_failure", 2, 0), (common, "both_failed", 2, 2)):
            code, report, _ = _dst_json(source)
            assert code == 0
            _dst_report(report, status, a, b)
        code, report, _ = _dst_json(oversize, "--strict")
        assert code == 1 and report["status"] == "parallel_only_failure"
        assert report["serial"]["exit_code"] == 0 and not report["serial"]["truncated"]
        run = report["parallel"]
        assert run["exit_code"] == 2 and run["truncated"] and run["error"] is None
        assert len(run["log"].encode("utf-8")) == 65536
        assert "DISCARDED-BEGINNING" not in run["log"] and "failure-at-end" in run["log"][-512:]
        code, report, _ = _dst_json(plain, "--strict", "--make", str(work / "missing-make"))
        assert code == 1 and report["status"] == "unmeasured" and not report["ok"]
        for name, jobs in (("serial", 1), ("parallel", 4)):
            run = report[name]
            assert run["jobs"] == jobs and run["exit_code"] is None
            assert isinstance(run["error"], str) and run["error"] and not run["truncated"]
        code, report, _ = _dst_json(plain, "--strict", "--timeout", "1e-12")
        assert code == 1 and report["status"] == "unmeasured" and not report["ok"]
        for name, jobs in (("serial", 1), ("parallel", 4)):
            run = report[name]
            assert run["jobs"] == jobs and run["exit_code"] is None
            assert run["error"] == "build timeout" and not run["truncated"]
        code, output, errors = _dst_call(("--help",))
        assert code == 0 and errors == ""
        assert all(flag in output for flag in ("--json", "--strict", "--out", "--target",
                                               "--makefile", "--make", "--timeout"))
        for argv in ((), (str(plain), "extra"), (str(plain), "--target"),
                     (str(plain), "--timeout", "nan"), (str(plain), "--unknown")):
            code, output, errors = _dst_call(argv)
            assert code == 2 and output == "" and "error:" in errors
        assert all(_dst_files(source) == before[source] for source in sources)


if __name__ == "__main__":
    raise SystemExit(main())
