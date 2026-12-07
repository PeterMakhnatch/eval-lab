from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import TypedDict

from . import runner
from .rt_common import canon

BACKENDS = ("omp", "agy")
MODES = ("writer", "reviewer", *runner.MODES)
HELP_TIMEOUT_SECONDS = 5
MAX_HELP_BYTES = 1 << 20
COMMON_FLAGS = {
    "omp": ("-p", "--model", "--no-skills", "--no-tools", "--no-pty", "--offline", "--mode",
            "--session-dir", "--system-prompt", "--cwd"),
    "agy": ("-p", "--model", "--effort", "--disable-slash-commands", "--print-timeout"),
}
WRITER_FLAGS = {"omp": ("--tools",), "agy": ("--add-dir", "--dangerously-skip-permissions")}
ANSI_STYLE = re.compile(rb"\x1b\[[0-9;:]*m")
OPTION = re.compile(
    rb"(--[a-zA-Z0-9][\w-]*|-[a-zA-Z0-9])(?=$|[\s=,|\[])"
    rb"(?:=[^\s,|]+| ?<[^>]*>| ?\[[^]]*\]| [A-Z][A-Z_0-9]*)?"
)
ALIAS_SEPARATOR = re.compile(rb"(?:[ \t]*[,|][ \t]*| )(?=-)")


class BackendCheck(TypedDict):
    status: str
    required_flags: list[str]
    missing_flags: list[str] | None
    detail: str


class Report(TypedDict):
    mode: str
    ok: bool
    backends: dict[str, BackendCheck]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.backend_flag_preflight",
        description="Check the flags advertised by installed seat backends. Run only --help.",
    )
    parser.add_argument("--backend", choices=("all", *BACKENDS), default="all")
    parser.add_argument("--mode", "--seat-mode", choices=MODES, default="writer",
                        help="check a seat role or a whole runner mode (review-loop includes a writer)")
    parser.add_argument("--omp-overlay", type=Path, default=Path(runner.DEFAULT_OVERLAY),
                        help="require --config for omp if this file exists, as in the runner")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless all selected checks pass")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _required_flags(backend: str, mode: str, overlay: bool) -> list[str]:
    assert backend in BACKENDS and mode in MODES
    flags = list(COMMON_FLAGS[backend])
    if mode != "reviewer":
        flags.extend(WRITER_FLAGS[backend])
    if backend == "omp" and overlay:
        flags.append("--config")
    return sorted(flags)


def _advertised_flags(raw: bytes) -> set[str]:
    assert len(raw) <= MAX_HELP_BYTES
    flags: set[str] = set()
    for line in ANSI_STYLE.sub(b"", raw).splitlines():
        line = line.lstrip()
        if not line.startswith(b"-"):
            continue
        start = 0
        for _ in range(len(line)):
            option = OPTION.match(line, start)
            if option is None:
                break
            flags.add(option[1].decode("ascii"))
            separator = ALIAS_SEPARATOR.match(line, option.end())
            if separator is None:
                break
            start = separator.end()
    return flags


def _check_backend(backend: str, required: list[str]) -> BackendCheck:
    assert backend in BACKENDS and required
    result: BackendCheck = dict(status="help_error", required_flags=required, missing_flags=None, detail="")
    with tempfile.TemporaryFile() as output:
        try:
            proc = subprocess.run((backend, "--help"), stdin=subprocess.DEVNULL, stdout=output,
                                  stderr=subprocess.STDOUT, timeout=HELP_TIMEOUT_SECONDS, check=False)
        except FileNotFoundError:
            result.update(status="missing_executable", detail="executable not found on PATH")
            return result
        except subprocess.TimeoutExpired:
            result["detail"] = f"--help timed out after {HELP_TIMEOUT_SECONDS} seconds"
            return result
        except OSError as exc:
            result["detail"] = f"cannot execute --help: {exc.strerror or type(exc).__name__}"
            return result
        if proc.returncode != 0:
            result["detail"] = f"--help exited with status {proc.returncode}"
            return result
        output.seek(0)
        raw = output.read(MAX_HELP_BYTES + 1)
    if len(raw) > MAX_HELP_BYTES:
        result["detail"] = f"--help output exceeds {MAX_HELP_BYTES} bytes"
        return result
    advertised = _advertised_flags(raw)
    if not advertised:
        result["detail"] = "--help listed no recognizable options"
        return result
    missing = [flag for flag in required if flag not in advertised]
    result.update(status="unsupported_option" if missing else "ok", missing_flags=missing,
                  detail="not advertised: " + ", ".join(missing) if missing else "all required options advertised")
    return result


def build_report(backend: str, mode: str, omp_overlay: Path) -> Report:
    assert backend in (*BACKENDS, "all") and mode in MODES
    selected = BACKENDS if backend == "all" else (backend,)
    overlay = "omp" in selected and omp_overlay.is_file()
    checks = {name: _check_backend(name, _required_flags(name, mode, overlay)) for name in selected}
    return {"ok": all(check["status"] == "ok" for check in checks.values()), "mode": mode, "backends": checks}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.backend, args.mode, args.omp_overlay)
        text = canon(report) if args.json else "\n".join(
            f"{name} ({args.mode}): {row['status']} — {row['detail']}" for name, row in report["backends"].items()
        )
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        print(text)
    except OSError as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_required(root: Path, overlay: Path | None, read_only: bool) -> dict[str, set[str]]:
    from unittest.mock import Mock

    run = Mock(spec=runner._Run, out_dir=root, overlay=overlay)
    commands = (
        runner._omp_argv(run, "dst-model", root, "dst", "dst-prompt", read_only),
        runner._agy_argv("dst-model", root, "dst-prompt", 5.0, read_only),
    )
    return {argv[0]: {token.partition("=")[0] for token in argv[1:] if token.startswith("-")} for argv in commands}


def _dst_help(available: set[str], missing: set[str], rng: random.Random) -> str:
    lines = ["  -p, --print  Print result" if flag == "-p" else f"  {flag}=<value>  Set option" for flag in sorted(available)]
    for flag in sorted(missing):
        lines.extend((f"  {flag}-extra  Different option", f"    This description mentions {flag}.", f"  --unrelated  See {flag} for details"))
        if flag == "-p":
            lines.append("  --print  Not a declaration of the short alias")
    rng.shuffle(lines)
    return "Usage: backend [options]\nOptions:\n" + "\n".join(lines) + "\n"


def _dst_capture(args: list[str], replies: dict[str, tuple[str, str]]) -> tuple[int, str]:
    from unittest.mock import patch

    calls: list[str] = []

    def simulate(argv, *, stdin, stdout, stderr, timeout, check):
        backend = argv[0]
        assert tuple(argv) == (backend, "--help") and backend in replies and backend not in calls
        assert stdin == subprocess.DEVNULL and stderr == subprocess.STDOUT and check is False
        assert 0 < timeout <= 60
        calls.append(backend)
        text, fault = replies[backend]
        if fault == "missing":
            raise FileNotFoundError(2, "not found", backend)
        if fault == "permission":
            raise PermissionError(13, "permission denied", backend)
        stdout.write(text.encode("utf-8"))
        if fault == "timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        assert fault in ("", "nonzero")
        return subprocess.CompletedProcess(argv, 1 if fault == "nonzero" else 0)

    output, errors = StringIO(), StringIO()
    with patch.object(subprocess, "run", side_effect=simulate), redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    assert sorted(calls) == sorted(replies) and not errors.getvalue()
    return code, output.getvalue()


def _dst_case(
    args: list[str], mode: str, required: dict[str, set[str]], available: dict[str, set[str]],
    faults: dict[str, str], rng: random.Random, out: Path,
) -> None:
    assert required.keys() == available.keys() and faults.keys() <= required.keys()
    replies = {}
    expected = {}
    for backend in sorted(required):
        missing = required[backend] - available[backend]
        fault = faults.get(backend, "")
        status = "unsupported_option" if missing else "ok"
        if fault:
            status = "missing_executable" if fault == "missing" else "help_error"
        expected[backend] = (status, sorted(required[backend]), None if fault else sorted(missing))
        replies[backend] = (_dst_help(available[backend], missing, rng), fault)
    ok = all(row[0] == "ok" for row in expected.values())
    code, output = _dst_capture([*args, "--json"], replies)
    assert code == 0
    report = json.loads(output)
    assert report["ok"] is ok and report["mode"] == mode and output == canon(report) + "\n"
    assert report["backends"].keys() == expected.keys()
    for backend, row in report["backends"].items():
        assert (row["status"], row["required_flags"], row["missing_flags"]) == expected[backend]
    code, repeated = _dst_capture([*args, "--strict", "--json", "--out", str(out)], replies)
    assert code == int(not ok) and repeated == output == out.read_text(encoding="utf-8")


def _dst_modes(root: Path, rng: random.Random, out: Path) -> None:
    absent, overlay = root / "absent.yml", root / "overlay.yml"
    overlay.write_text("{}\n", encoding="utf-8")
    writer = _dst_required(root, None, False)
    reviewer = _dst_required(root, None, True)
    args = ["--omp-overlay", str(absent)]
    _dst_case(args, "writer", writer, writer, {}, rng, out)
    _dst_case([*args, "--seat-mode", "reviewer"], "reviewer", reviewer, reviewer, {}, rng, out)
    _dst_case(args, "writer", writer, reviewer, {}, rng, out)
    for mode in runner.MODES:
        _dst_case([*args, "--mode", mode], mode, writer, writer, {}, rng, out)
    for mode in ("reviewer", "writer"):
        configured = _dst_required(root, overlay, mode == "reviewer")
        base = reviewer if mode == "reviewer" else writer
        _dst_case(["--omp-overlay", str(overlay), "--mode", mode], mode, configured, base, {}, rng, out)
    for backend in BACKENDS:
        required = {backend: writer[backend]}
        _dst_case([*args, "--backend", backend], "writer", required, {backend: writer[backend] - {"-p"}}, {}, rng, out)


def _dst_faults(root: Path, rng: random.Random, out: Path) -> None:
    required = _dst_required(root, None, False)
    args = ["--backend", "all", "--omp-overlay", str(root / "absent.yml")]
    for fault in ("missing", "nonzero", "timeout", "permission"):
        for backend in BACKENDS:
            _dst_case(args, "writer", required, required, {backend: fault}, rng, out)
    for _ in range(12):
        faults = {name: rng.choice(("", "missing", "nonzero", "timeout", "permission")) for name in BACKENDS}
        available = {name: {flag for flag in sorted(required[name]) if rng.randrange(4)} for name in BACKENDS}
        _dst_case(args, "writer", required, available, faults, rng, out)
    for unreadable in ("", "x" * (MAX_HELP_BYTES + 1)):
        code, output = _dst_capture(["--backend", "omp", "--strict", "--json"], {"omp": (unreadable, "")})
        row = json.loads(output)["backends"]["omp"]
        assert code == 1 and row["status"] == "help_error" and row["missing_flags"] is None
    replies = {"agy": ("", "missing"), "omp": ("  --unrelated  Other option\n", "")}
    code, text = _dst_capture([*args, "--strict"], replies)
    assert code == 1 and "missing_executable" in text and "unsupported_option" in text and "--no-skills" in text


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="backend-flag-dst-") as raw:
        scratch = Path(raw)
        out = scratch / "nested" / "report.txt"
        code, output = _dst_capture(["--help"], {})
        assert code == 0 and all(flag in output for flag in ("--backend", "--mode", "--json", "--strict", "--out"))
        rng = random.Random(1729)
        _dst_modes(scratch, rng, out)
        _dst_faults(scratch, rng, out)


if __name__ == "__main__":
    raise SystemExit(main())
