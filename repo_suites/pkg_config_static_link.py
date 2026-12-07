from __future__ import annotations

import argparse
import json
import os
import random
import re
import shlex
import signal
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from io import StringIO
from pathlib import Path
from typing import Any, BinaryIO

from .rt_common import canon

COMMAND_TIMEOUT = 20.0
MAX_PROCESS_OUTPUT = 64 * 1024
MAX_FLAGS = 4096
MAX_DETAIL = 16 * 1024
TRUNCATED = "[output truncated]\n"
SOURCE = "int main(void) { return 0; }\n"
STATIC_TAIL = "-Wl,--no-gc-sections,--unresolved-symbols=report-all,--error-unresolved-symbols"
UNDEFINED = re.compile(r": (?:error: )?(?:undefined reference to\s+\S|undefined symbol:\s*\S)")


def _value(raw: str) -> str:
    if not raw or "\0" in raw:
        raise argparse.ArgumentTypeError("expected a nonempty value without NUL")
    return raw


def _name(raw: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._+-]{0,254}", raw):
        raise argparse.ArgumentTypeError("expected a package or library name, not a path or option")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.pkg_config_static_link",
        description=(
            "Audit a pkg-config package with GNU/ELF linker flags. Link a tiny C program against "
            "the exact shared library, then against its whole static archive; never run the output."
        ),
        epilog=(
            "Requires pkg-config, a C compiler, and a GNU ld/gold/lld-compatible ELF linker with "
            "scoped --whole-archive support. Only the target is forced static; dependency flags "
            "keep their pkg-config order. Use only trusted tools and package metadata."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("--package", required=True, type=_name, help="pkg-config module name")
    parser.add_argument("--library", type=_name, help="name after -l in Libs; defaults to PACKAGE")
    parser.add_argument("--cc", default="cc", type=_value, help="C compiler driver executable (default: cc)")
    parser.add_argument(
        "--pkg-config", default="pkg-config", type=_value, help="pkg-config executable (default: pkg-config)"
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the audit status is ok")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _read_output(stream: BinaryIO) -> str:
    size = stream.seek(0, os.SEEK_END)
    offset = max(0, size - MAX_PROCESS_OUTPUT)
    stream.seek(offset)
    text = stream.read(MAX_PROCESS_OUTPUT).decode("utf-8", errors="replace")
    return (TRUNCATED if offset else "") + text


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["LC_ALL"] = "C"
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        with subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, env=environment,
            start_new_session=True,
        ) as process:
            try:
                code = process.wait(timeout=COMMAND_TIMEOUT)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                raise
        return subprocess.CompletedProcess(argv, code, _read_output(stdout), _read_output(stderr))


def _diagnostic(process: subprocess.CompletedProcess[str]) -> str:
    parts = [part.strip() for part in (process.stdout, process.stderr) if part.strip()]
    detail = "\n".join(parts) or f"command exited with status {process.returncode}"
    if len(detail) > MAX_DETAIL:
        detail = "[diagnostic truncated]\n" + detail[-MAX_DETAIL:]
    return detail


def _target_file(flag: str, library: str, static: bool) -> str | None:
    stem = f"lib{library}"
    suffix = ".a" if static else ".so"
    if flag == f"-l{library}":
        return f"-l:{stem}{suffix}"
    if flag.startswith("-") and not flag.startswith("-l:"):
        return None
    directory, slash, name = flag.removeprefix("-l:").rpartition("/")
    if name not in (stem + ".a", stem + ".so") and not name.startswith(stem + ".so."):
        return None
    prefix = ("-l:" if flag.startswith("-l:") else "") + directory + slash
    return prefix + (name if not static and name.startswith(stem + ".so") else stem + suffix)


def _link_flags(text: str, library: str, static: bool) -> list[str]:
    if text.startswith(TRUNCATED):
        raise ValueError(f"pkg-config output exceeded {MAX_PROCESS_OUTPUT} bytes")
    flags = shlex.split(text)
    if len(flags) > MAX_FLAGS:
        raise ValueError(f"pkg-config returned more than {MAX_FLAGS} flags")
    result: list[str] = []
    found = False
    args = iter(flags)
    for arg in args:
        if arg == "-l":
            name = next(args, "")
            if not name:
                raise ValueError("missing name after -l in pkg-config output")
            arg = "-l" + name
        target = _target_file(arg, library, static)
        if target is None:
            result.append(arg)
        elif found:
            result.append(target)
        else:
            mode = "--whole-archive" if static else "-Bdynamic,--no-as-needed"
            result.extend((f"-Wl,--push-state,{mode}", target, "-Wl,--pop-state"))
            found = True
    if not found:
        raise ValueError(f"pkg-config did not identify lib{library}; check --library")
    return result


def _metadata(tool: str, package: str, library: str, static: bool) -> list[str]:
    switches = ("--static", "--libs") if static else ("--libs",)
    process = _run((tool, *switches, package))
    if process.returncode:
        raise ValueError(_diagnostic(process))
    return _link_flags(process.stdout, library, static)


def _report(package: str, library: str, stage: str, detail: str, status: str = "unmeasured") -> dict[str, Any]:
    assert stage in ("shared_flags", "shared_link", "static_flags", "static_link")
    assert status in ("ok", "static_unresolved", "unmeasured")
    return {"schema": 1, "status": status, "stage": stage, "detail": detail, "package": package, "library": library}


def probe(package: str, library: str, cc: str, pkg_config: str) -> dict[str, Any]:
    stage = "shared_flags"
    try:
        with tempfile.TemporaryDirectory(prefix="pkg-config-static-link-") as workspace:
            source = Path(workspace) / "main.c"
            source.write_text(SOURCE, encoding="ascii")
            for static in (False, True):
                mode = "static" if static else "shared"
                stage = f"{mode}_flags"
                flags = _metadata(pkg_config, package, library, static)
                stage = f"{mode}_link"
                if static:
                    flags.append(STATIC_TAIL)
                output = source.with_name(mode)
                linked = _run((cc, str(source), *flags, "-o", str(output)))
                if linked.returncode != 0:
                    if static and linked.returncode > 0:
                        for line in linked.stderr.splitlines():
                            if UNDEFINED.search(line):
                                return _report(package, library, stage, line[:MAX_DETAIL], "static_unresolved")
                    return _report(package, library, stage, _diagnostic(linked))
                if not output.is_file():
                    return _report(package, library, stage, "linker returned success without an output file")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return _report(package, library, stage, str(exc)[:MAX_DETAIL])
    return _report(package, library, stage, "Shared library and whole static archive both linked.", "ok")


def format_text(report: Mapping[str, Any]) -> str:
    heading = (
        f"status={report['status']} stage={report['stage']} "
        f"package={report['package']} library={report['library']}"
    )
    return f"{heading}\n{report['detail']}"


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and report["status"] != "ok")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    library = args.library if args.library is not None else args.package
    report = probe(args.package, library, args.cc, args.pkg_config)
    try:
        return _emit(args, report)
    except OSError as exc:
        parser.error(f"cannot write output: {exc}")
    raise AssertionError("unreachable")


class _DstLinkModel:
    def __init__(self, seed: int, fault: str, library: str) -> None:
        self.fault = fault
        self.library = library
        self.trace: list[str] = []
        self.common = ["-pthread", "-ldl", "-lm"]
        random.Random(seed).shuffle(self.common)

    def metadata(self, static: bool) -> str:
        target = f"-l{self.library}"
        if self.fault == "direct":
            target = f"'/sdk/lib files/lib{self.library}.so.2'"
        if self.fault == "wrong_target" and static:
            target = "-lother"
        flags = ["-L'/sdk/lib files'", *self.common, target]
        if not static:
            flags.append("-lsharedonly")
        elif self.fault == "bad_order":
            flags.insert(0, "-lprivate")
        elif self.fault == "bad_quote":
            return "'"
        elif self.fault not in ("missing_private", "lld"):
            flags.append("-lprivate")
        if self.fault == "repeat":
            flags.append(target)
        return " ".join(flags)

    def link(self, argv: Sequence[str], static: bool) -> tuple[int, str]:
        mode = "--whole-archive" if static else "--no-as-needed"
        suffix = ".a" if static else ".so"
        target = f"-l:lib{self.library}{suffix}"
        if self.fault == "direct":
            target = f"/sdk/lib files/lib{self.library}{suffix}" + ("" if static else ".2")
        assert 0 < len(argv) < 64 and argv.count(target) == (2 if self.fault == "repeat" else 1)
        pos = argv.index(target)
        assert mode in argv[pos - 1].split(",") and argv[pos + 1] == "-Wl,--pop-state"
        assert sum(mode in arg.split(",") for arg in argv) == 1
        assert "-L/sdk/lib files" in argv and [f for f in argv if f in self.common] == self.common
        assert ("-lsharedonly" in argv) != static
        if self.fault == "timeout":
            raise subprocess.TimeoutExpired(argv, COMMAND_TIMEOUT)
        if self.fault == "shared_fail" or (static and self.fault == "no_archive"):
            return 1, f"ld: cannot find {target}: No such file or directory"
        if static and "-lprivate" not in argv[pos + 1:]:
            if self.fault == "lld":
                return 1, "ld.lld: error: undefined symbol: private_api"
            return 1, "ld: libverify.a(api.o): undefined reference to `private_api'"
        if self.fault != "no_output":
            Path(argv[argv.index("-o") + 1]).touch()
        return 0, ""

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        assert len(self.trace) < 4
        if argv[0] == "pkg-dst":
            static = "--static" in argv
            switches = ("--static", "--libs") if static else ("--libs",)
            assert tuple(argv[1:]) == (*switches, "demo")
            self.trace.append("static_flags" if static else "shared_flags")
            if self.fault == "os_fault":
                raise FileNotFoundError("pkg-dst unavailable")
            if static and self.fault == "metadata_fail":
                return subprocess.CompletedProcess(argv, 1, "", "pkg-config: private package not found")
            return subprocess.CompletedProcess(argv, 0, self.metadata(static), "")
        assert argv[0] == "cc-dst"
        static = self.trace[-1] == "static_flags"
        self.trace.append("static_link" if static else "shared_link")
        code, diagnostic = self.link(argv, static)
        return subprocess.CompletedProcess(argv, code, "", diagnostic)


def _dst_main(model: _DstLinkModel, args: Sequence[str]) -> tuple[int, str]:
    from unittest.mock import patch

    output = StringIO()
    errors = StringIO()
    common = ["--package", "demo", "--cc", "cc-dst", "--pkg-config", "pkg-dst"]
    if model.library != "demo":
        common.extend(("--library", model.library))
    with patch(f"{__name__}._run", model), redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main([*common, *args])
        except SystemExit as exc:
            assert exc.code == 0, errors.getvalue()
            code = 0
    assert not errors.getvalue()
    return code, output.getvalue()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    stages = ("shared_flags", "shared_link", "static_flags", "static_link")
    cases = (
        ("clean", "ok", 4), ("direct", "ok", 4), ("repeat", "ok", 4),
        ("missing_private", "static_unresolved", 4), ("bad_order", "static_unresolved", 4),
        ("lld", "static_unresolved", 4), ("no_archive", "unmeasured", 4),
        ("wrong_target", "unmeasured", 3), ("bad_quote", "unmeasured", 3),
        ("metadata_fail", "unmeasured", 3), ("no_output", "unmeasured", 2),
        ("shared_fail", "unmeasured", 2), ("timeout", "unmeasured", 2),
        ("os_fault", "unmeasured", 1),
    )
    for seed, (fault, status, count) in enumerate(cases):
        model = _DstLinkModel(seed, fault, "demo" if seed == 0 else "verify")
        code, text = _dst_main(model, ("--json", "--strict"))
        row = json.loads(text)
        assert tuple(model.trace) == stages[:count]
        assert (code, row["status"], row["stage"]) == (int(status != "ok"), status, stages[count - 1])
        assert row["package"] == "demo" and row["library"] == model.library
        assert row["detail"] and text == canon(row) + "\n"
        if status == "static_unresolved":
            assert "private_api" in row["detail"]
    code, text = _dst_main(_DstLinkModel(1, "missing_private", "verify"), ())
    assert code == 0 and "static_unresolved" in text and "private_api" in text
    code, text = _dst_main(_DstLinkModel(1, "clean", "demo"), ("--help",))
    assert code == 0 and "--library" in text and "--strict" in text
    with tempfile.TemporaryDirectory(dir=root) as raw:
        out = Path(raw) / "nested" / "report.json"
        code, text = _dst_main(_DstLinkModel(2, "clean", "demo"), ("--out", str(out), "--json"))
        assert code == 0 and not text and json.loads(out.read_bytes())["status"] == "ok"


if __name__ == "__main__":
    raise SystemExit(main())
