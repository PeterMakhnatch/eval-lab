from __future__ import annotations

import argparse
import ast
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import venv
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import canon

SCHEMA = 1
STATUSES = ("ok", "conflicts", "pip_unavailable", "pip_failed", "interpreter_unavailable", "timeout")
MEASURED = frozenset({"ok", "conflicts"})
FINDING_KINDS = ("missing", "incompatible", "unsupported")
FINDING_FIELDS = ("package", "version", "requirement", "installed", "installed_version")
PROBE_FIELDS = frozenset({"executable", "prefix", "version", "pip", "pip_version"})
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_TIMEOUT_SECONDS = 3600.0
MAX_OUTPUT_BYTES = 1 << 20
MAX_DIAGNOSTIC_BYTES = 64 * 1024
MAX_PROBE_BYTES = 64 * 1024
MAX_FINDINGS = 10_000
MAX_DETAIL_CHARS = 500
CLEAN_LINE = "No broken requirements found."
PIP_ENV = {
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PIP_NO_INPUT": "1",
    "PIP_NO_COLOR": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONIOENCODING": "utf-8",
}
_HEAD = r"(?P<package>\S+) (?P<version>\S+)"
PATTERNS = (
    ("missing", re.compile(_HEAD + r" requires (?P<requirement>\S.*), which is not installed\.")),
    ("incompatible", re.compile(
        _HEAD + r" has requirement (?P<requirement>\S.*), but you have (?P<installed>\S+) (?P<installed_version>\S+)\."
    )),
    ("unsupported", re.compile(_HEAD + r" is not supported on this platform\.?")),
)
PIP_MISSING = re.compile(r"No module named '?pip(?:\.__main__)?'?(?:;|\s*$)", re.MULTILINE)
PROBE = r'''
import importlib.util
import sys
spec = importlib.util.find_spec("pip")
pip_version = None
if spec is not None:
    try:
        from importlib import metadata
        pip_version = metadata.version("pip")
    except Exception:
        pip_version = None
print(ascii({
    "executable": sys.executable,
    "prefix": sys.prefix,
    "version": "%d.%d.%d" % tuple(sys.version_info[:3]),
    "pip": spec is not None,
    "pip_version": pip_version,
}))
'''

Completed = tuple[int, bytes, bytes]
Runner = Callable[[Sequence[str], float], Completed]


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number in (0, {MAX_TIMEOUT_SECONDS:g}]") from exc
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError(f"must be a number in (0, {MAX_TIMEOUT_SECONDS:g}]")
    return value


def _python(raw: str) -> str:
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise argparse.ArgumentTypeError("interpreter path must be valid UTF-8") from exc
    if not raw or "\x00" in raw:
        raise argparse.ArgumentTypeError("expected a nonempty interpreter path or command name")
    return raw


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_package_conflicts",
        description=(
            "Run 'pip check' with the selected verifier interpreter. Separate missing or incompatible "
            "dependencies from an interpreter that cannot run pip. Only ok and conflicts are measured."
        ),
        epilog="Both interpreter calls run in an empty temporary directory with the inherited environment.",
    )
    parser.add_argument("--python", type=_python, default=sys.executable, metavar="EXECUTABLE",
                        help="verifier interpreter (default: current Python)")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT_SECONDS, metavar="SECONDS",
                        help=f"limit for each interpreter call (default: {DEFAULT_TIMEOUT_SECONDS:g})")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 unless pip check ran and found no broken requirements")
    parser.add_argument("--out", type=Path, metavar="FILE", help="write the report to FILE instead of stdout")
    return parser


def _executable(raw: str) -> str:
    assert raw
    if os.sep in raw or (os.altsep is not None and os.altsep in raw):
        return raw if os.path.isabs(raw) else os.path.join(os.getcwd(), raw)
    return raw


def subprocess_runner(argv: Sequence[str], timeout: float) -> Completed:
    assert argv and 0 < timeout <= MAX_TIMEOUT_SECONDS
    with (
        tempfile.TemporaryDirectory(prefix="verifier-pip-check-") as cwd,
        tempfile.TemporaryFile() as out,
        tempfile.TemporaryFile() as err,
    ):
        try:
            completed = subprocess.run(
                list(argv), cwd=cwd, env={**os.environ, **PIP_ENV}, stdin=subprocess.DEVNULL,
                stdout=out, stderr=err, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"{Path(argv[0]).name} timed out after {timeout:g}s") from exc
        out.seek(0)
        stdout = out.read(MAX_OUTPUT_BYTES + 1)
        size = err.seek(0, os.SEEK_END)
        err.seek(max(0, size - MAX_DIAGNOSTIC_BYTES))
        return completed.returncode, stdout, err.read(MAX_DIAGNOSTIC_BYTES)


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:MAX_DETAIL_CHARS] if lines else ""


def _attempt(argv: Sequence[str], timeout: float, runner: Runner) -> tuple[Completed | None, str, str]:
    try:
        completed = runner(argv, timeout)
    except TimeoutError as exc:
        return None, "timeout", str(exc)[:MAX_DETAIL_CHARS]
    except OSError as exc:
        reason = exc.strerror or str(exc)
        return None, "interpreter_unavailable", f"cannot start interpreter: {type(exc).__name__}: {reason}"[:MAX_DETAIL_CHARS]
    code, stdout, stderr = completed
    assert isinstance(code, int) and isinstance(stdout, bytes) and isinstance(stderr, bytes)
    return completed, "", ""


def _probe_fields(completed: Completed) -> dict[str, Any]:
    code, stdout, stderr = completed
    if code != 0:
        detail = _last_line(stderr.decode("utf-8", errors="replace")) or "no diagnostic"
        raise ValueError(f"interpreter probe exited {code}: {detail}")
    if len(stdout) > MAX_PROBE_BYTES:
        raise ValueError("interpreter probe output is too large")
    try:
        value = ast.literal_eval(stdout.decode("ascii").strip())
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        raise ValueError("invalid interpreter probe output") from exc
    if not isinstance(value, dict) or set(value) != PROBE_FIELDS:
        raise ValueError("invalid interpreter probe fields")
    if not isinstance(value["pip"], bool) or not all(
        isinstance(value[key], str) for key in ("executable", "prefix", "version")
    ):
        raise ValueError("invalid interpreter probe values")
    if value["pip_version"] is not None and not isinstance(value["pip_version"], str):
        raise ValueError("invalid interpreter probe pip version")
    for item in value.values():
        if isinstance(item, str):
            item.encode("utf-8")
    return value


def _finding(line: str) -> dict[str, Any] | None:
    for kind, pattern in PATTERNS:
        match = pattern.fullmatch(line)
        if match is not None:
            groups = match.groupdict()
            return {"kind": kind, **{field: groups.get(field) for field in FINDING_FIELDS}}
    return None


def _finding_key(item: Mapping[str, Any]) -> tuple[str, ...]:
    return (item["kind"], *(item[field] or "" for field in FINDING_FIELDS))


def _failure(code: int, lines: Sequence[str], errors: str) -> str:
    if code < 0:
        return f"pip check killed by signal {-code}"
    unrecognized = [line for line in lines if line != CLEAN_LINE and _finding(line) is None]
    if unrecognized:
        return f"pip check exited {code}; unrecognized output: {unrecognized[0][:MAX_DETAIL_CHARS]!a}"
    if code == 0:
        return "pip check exited 0 without the clean marker or with findings"
    if code == 1 and not lines:
        return "pip check exited 1 without findings: " + (_last_line(errors) or "no diagnostic")
    return f"pip check exited {code}: " + (_last_line(errors) or "no diagnostic")


def classify(completed: Completed) -> tuple[str, list[dict[str, Any]], str]:
    code, stdout, stderr = completed
    if len(stdout) > MAX_OUTPUT_BYTES:
        return "pip_failed", [], f"pip check output exceeds {MAX_OUTPUT_BYTES} bytes"
    lines = [line.rstrip() for line in stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]
    errors = stderr.decode("utf-8", errors="replace")
    if code != 0 and not lines and PIP_MISSING.search(errors) is not None:
        return "pip_unavailable", [], _last_line(errors)
    if code == 0 and lines == [CLEAN_LINE]:
        return "ok", [], ""
    if code == 1 and 0 < len(lines) <= MAX_FINDINGS:
        parsed = [_finding(line) for line in lines]
        findings = [item for item in parsed if item is not None]
        if len(findings) == len(lines):
            return "conflicts", sorted(findings, key=_finding_key), ""
    return "pip_failed", [], _failure(code, lines, errors)


def _finish(
    report: dict[str, Any], status: str, findings: list[dict[str, Any]], detail: str, returncode: int | None
) -> dict[str, Any]:
    assert status in STATUSES and len(findings) <= MAX_FINDINGS
    assert (status == "conflicts") == bool(findings)
    counts = dict.fromkeys(FINDING_KINDS, 0)
    for item in findings:
        counts[item["kind"]] += 1
    report.update(
        status=status, measured=status in MEASURED, ok=status == "ok", returncode=returncode,
        counts=counts, findings=findings, detail=detail[:MAX_DETAIL_CHARS],
    )
    assert sum(counts.values()) == len(findings)
    return report


def check_interpreter(
    python: str, timeout: float = DEFAULT_TIMEOUT_SECONDS, runner: Runner = subprocess_runner
) -> dict[str, Any]:
    assert python and 0 < timeout <= MAX_TIMEOUT_SECONDS
    executable = _executable(python)
    report: dict[str, Any] = {
        "schema": SCHEMA, "python": python, "executable": None, "prefix": None,
        "python_version": None, "pip_version": None,
    }
    completed, status, detail = _attempt((executable, "-B", "-c", PROBE), timeout, runner)
    if completed is None:
        return _finish(report, status, [], detail, None)
    try:
        probe = _probe_fields(completed)
    except ValueError as exc:
        return _finish(report, "interpreter_unavailable", [], str(exc), completed[0])
    report.update(executable=probe["executable"], prefix=probe["prefix"],
                  python_version=probe["version"], pip_version=probe["pip_version"])
    if not probe["pip"]:
        return _finish(report, "pip_unavailable", [], "pip is not importable by the selected interpreter", None)
    completed, status, detail = _attempt((executable, "-B", "-m", "pip", "check"), timeout, runner)
    if completed is None:
        return _finish(report, status, [], detail, None)
    status, findings, detail = classify(completed)
    return _finish(report, status, findings, detail, completed[0])


def _finding_text(item: Mapping[str, Any]) -> str:
    head = f"{item['kind']}: {item['package']!a} {item['version']!a}"
    if item["kind"] == "missing":
        return f"{head} requires {item['requirement']!a}"
    if item["kind"] == "incompatible":
        return f"{head} requires {item['requirement']!a}; installed {item['installed']!a} {item['installed_version']!a}"
    return f"{head} is not supported on this platform"


def format_text(report: Mapping[str, Any]) -> str:
    measured = "measured" if report["measured"] else "unmeasured"
    lines = [
        f"Verifier pip check: {report['status']} ({measured})",
        f"python: {report['python']!a} -> {report['executable']!a} {report['python_version'] or 'unknown'}",
        f"pip: {report['pip_version'] or 'unknown'}",
    ]
    if report["status"] == "conflicts":
        lines.append(" ".join(f"{kind}={report['counts'][kind]}" for kind in FINDING_KINDS))
    lines.extend(f"  {_finding_text(item)}" for item in report["findings"])
    if report["detail"]:
        lines.append(f"detail: {report['detail']!a}")
    return "\n".join(lines)


def _execute(parser: argparse.ArgumentParser, args: argparse.Namespace, runner: Runner) -> int:
    report = check_interpreter(args.python, args.timeout, runner)
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
        except OSError as exc:
            parser.error(f"cannot write {args.out}: {exc}")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return _execute(parser, args, subprocess_runner)


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_probe(pip: bool) -> Completed:
    value = {"executable": "/venv/bin/python", "prefix": "/venv", "version": "3.12.7",
             "pip": pip, "pip_version": "24.2" if pip else None}
    return 0, (ascii(value) + "\n").encode("ascii"), b""


def _dst_runner(steps: Sequence[Completed | OSError], calls: list[tuple[str, ...]]) -> Runner:
    queue = list(steps)

    def run(argv: Sequence[str], timeout: float) -> Completed:
        assert queue and 0 < timeout <= MAX_TIMEOUT_SECONDS
        calls.append(tuple(argv))
        step = queue.pop(0)
        if isinstance(step, OSError):
            raise step
        return step

    return run


def _dst_scenarios() -> dict[str, tuple[list[Completed | OSError], str]]:
    probe = _dst_probe(True)
    return {
        "clean": ([probe, (0, b"No broken requirements found.\n", b"")], "ok"),
        "missing": ([probe, (1, b"alpha 1.0 requires beta, which is not installed.\n", b"")], "conflicts"),
        "incompatible": ([probe, (1, b"alpha 1.0 has requirement beta<2,>=1, but you have beta 2.3.\n", b"")],
                         "conflicts"),
        "probe_no_pip": ([_dst_probe(False)], "pip_unavailable"),
        "run_no_pip": ([probe, (1, b"", b"/venv/bin/python: No module named pip\n")], "pip_unavailable"),
        "no_main": ([probe, (1, b"", b"python: No module named pip.__main__; 'pip' is a package and cannot "
                                     b"be directly executed\n")], "pip_unavailable"),
        "broken_pip": ([probe, (1, b"", b"ModuleNotFoundError: No module named 'pip._internal'\n")], "pip_failed"),
        "garbage": ([probe, (1, b"something odd\n", b"")], "pip_failed"),
        "zero_with_findings": ([probe, (0, b"alpha 1.0 requires beta, which is not installed.\n", b"")],
                               "pip_failed"),
        "silent_failure": ([probe, (1, b"", b"")], "pip_failed"),
        "signal": ([probe, (-9, b"", b"")], "pip_failed"),
        "oversized": ([probe, (1, b"x" * (MAX_OUTPUT_BYTES + 1), b"")], "pip_failed"),
        "probe_missing": ([FileNotFoundError(2, "No such file or directory")], "interpreter_unavailable"),
        "probe_denied": ([PermissionError(13, "Permission denied")], "interpreter_unavailable"),
        "probe_garbage": ([(0, b"not a report\n", b"")], "interpreter_unavailable"),
        "probe_fields": ([(0, b"{'executable': '/x'}\n", b"")], "interpreter_unavailable"),
        "probe_exit": ([(1, b"", b"SyntaxError: invalid syntax\n")], "interpreter_unavailable"),
        "probe_timeout": ([TimeoutError("python timed out after 1s")], "timeout"),
        "check_timeout": ([probe, TimeoutError("python timed out after 1s")], "timeout"),
    }


def _dst_invariants(report: Mapping[str, Any]) -> None:
    assert report["schema"] == SCHEMA and report["status"] in STATUSES
    assert report["measured"] == (report["status"] in MEASURED)
    assert report["ok"] == (report["status"] == "ok")
    assert (report["status"] == "conflicts") == bool(report["findings"])
    assert sum(report["counts"].values()) == len(report["findings"])
    assert report["findings"] == sorted(report["findings"], key=_finding_key)
    assert report["status"] in MEASURED or report["detail"]
    assert report["status"] != "ok" or not report["detail"]
    assert canon(report) == canon(json.loads(canon(report)))


def _dst_fixed() -> dict[str, Any]:
    reports: dict[str, Any] = {}
    for name, (steps, expected) in _dst_scenarios().items():
        calls: list[tuple[str, ...]] = []
        report = check_interpreter("/venv/bin/python", 5.0, _dst_runner(steps, calls))
        assert report["status"] == expected, (name, report)
        assert len(calls) == len(steps) and calls[0] == ("/venv/bin/python", "-B", "-c", PROBE)
        assert len(calls) == 1 or calls[1] == ("/venv/bin/python", "-B", "-m", "pip", "check")
        _dst_invariants(report)
        reports[name] = report
    assert reports["missing"]["findings"] == [{"kind": "missing", "package": "alpha", "version": "1.0",
                                              "requirement": "beta", "installed": None, "installed_version": None}]
    incompatible = reports["incompatible"]["findings"][0]
    assert incompatible["requirement"] == "beta<2,>=1" and incompatible["installed_version"] == "2.3"
    assert reports["clean"]["pip_version"] == "24.2" and reports["clean"]["returncode"] == 0
    assert reports["probe_no_pip"]["python_version"] == "3.12.7" and reports["probe_no_pip"]["returncode"] is None
    assert "unrecognized output" in reports["garbage"]["detail"]
    assert "signal 9" in reports["signal"]["detail"]
    return reports


def _dst_line(rng: random.Random, kind: str) -> str:
    package = rng.choice(("alpha", "Beta.Pkg", "gamma_x", "delta-y"))
    version = f"{rng.randrange(10)}.{rng.randrange(10)}"
    dependency = rng.choice(("zeta", "eta-lib", "Theta.Core"))
    if kind == "missing":
        return f"{package} {version} requires {dependency}, which is not installed."
    if kind == "incompatible":
        marker = rng.choice(("", '; python_version >= "3.8"'))
        requirement = f"{dependency}<{rng.randrange(1, 5)},>=0.1{marker}"
        return f"{package} {version} has requirement {requirement}, but you have {dependency} {rng.randrange(5, 9)}.0."
    return f"{package} {version} is not supported on this platform"


def _dst_random_case(rng: random.Random) -> tuple[Completed, str, dict[str, int]]:
    kinds = [rng.choice(FINDING_KINDS) for _ in range(rng.randrange(1, 9))]
    lines = [_dst_line(rng, kind) for kind in kinds]
    fault = rng.randrange(8)
    expected = "conflicts"
    if fault == 0:
        lines.insert(rng.randrange(len(lines) + 1), "Traceback (most recent call last):")
        expected = "pip_failed"
    code = 0 if fault == 1 else 1
    expected = "pip_failed" if fault == 1 else expected
    newline = rng.choice(("\n", "\r\n"))
    stderr = b"WARNING: Ignoring invalid distribution ~lpha\n" if rng.randrange(2) else b""
    zero = dict.fromkeys(FINDING_KINDS, 0)
    counts = {kind: kinds.count(kind) for kind in FINDING_KINDS} if expected == "conflicts" else zero
    return (code, newline.join(lines).encode("utf-8") + newline.encode("ascii"), stderr), expected, counts


def _dst_random(seed: int, steps: int) -> list[str]:
    assert 0 < steps <= 1024
    rng = random.Random(seed)
    names = sorted(_dst_scenarios())
    rendered: list[str] = []
    scripted: list[Completed | OSError]
    counts: dict[str, int] | None
    for _ in range(steps):
        if rng.randrange(3) == 0:
            scripted, expected = _dst_scenarios()[rng.choice(names)]
            counts = None
        else:
            case, expected, counts = _dst_random_case(rng)
            scripted = [_dst_probe(True), case]
        report = check_interpreter("python3", 1.0 + rng.randrange(10), _dst_runner(scripted, []))
        assert report["status"] == expected, (seed, report)
        assert counts is None or report["counts"] == counts
        _dst_invariants(report)
        rendered.append(canon(report))
    return rendered


def _dst_venv(root: Path) -> tuple[Path, Path]:
    env = root / "verifier-venv"
    venv.create(env, with_pip=False, symlinks=os.name != "nt", clear=True)
    sites = sorted((env / "lib").glob("python*/site-packages"))
    assert len(sites) == 1
    return env / "bin" / "python", sites[0]


def _dst_stub_pip(site: Path, with_main: bool, code: int, stdout: str) -> None:
    package = site / "pip"
    package.mkdir(exist_ok=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    info = site / "pip-0.0.dst.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: pip\nVersion: 0.0.dst\n", encoding="utf-8")
    (package / "stdout.txt").write_text(stdout, encoding="utf-8")
    (package / "code.txt").write_text(str(code), encoding="ascii")
    main_path = package / "__main__.py"
    if not with_main:
        main_path.unlink(missing_ok=True)
        return
    main_path.write_text(
        "import pathlib, sys\n"
        "here = pathlib.Path(__file__).resolve().parent\n"
        "if sys.argv[1:] != ['check']:\n"
        "    raise SystemExit(9)\n"
        "sys.stdout.write((here / 'stdout.txt').read_text(encoding='utf-8'))\n"
        "raise SystemExit(int((here / 'code.txt').read_text(encoding='ascii')))\n",
        encoding="utf-8",
    )


def _dst_real_json(argv: Sequence[str], expected_code: int) -> dict[str, Any]:
    code, output, errors = _capture(lambda: main(argv))
    assert code == expected_code and errors == "", (argv, code, errors)
    report = json.loads(output)
    assert output == canon(report) + "\n"
    _dst_invariants(report)
    return report


def _dst_real(root: Path) -> None:
    python, site = _dst_venv(root)
    base = ("--python", str(python), "--timeout", "30", "--json", "--strict")
    absent = _dst_real_json(base, 1)
    assert absent["status"] == "pip_unavailable" and absent["returncode"] is None
    assert Path(absent["prefix"]).resolve() == python.parent.parent.resolve()
    _dst_stub_pip(site, False, 0, "")
    no_main = _dst_real_json(base, 1)
    assert no_main["status"] == "pip_unavailable" and no_main["pip_version"] == "0.0.dst"
    assert no_main["returncode"] == 1 and "__main__" in no_main["detail"]
    _dst_stub_pip(site, True, 0, CLEAN_LINE + "\n")
    target = root / "nested" / "clean.json"
    code, output, errors = _capture(lambda: main((*base, "--out", str(target))))
    assert code == 0 and output == "" and errors == ""
    clean = json.loads(target.read_text(encoding="utf-8"))
    assert clean["status"] == "ok" and clean["ok"] and clean["returncode"] == 0
    conflicts = "alpha 1.0 requires beta, which is not installed.\nbeta 3.0 has requirement zeta<2, but you have zeta 2.5.\n"
    _dst_stub_pip(site, True, 1, conflicts)
    broken = _dst_real_json(base, 1)
    assert broken["status"] == "conflicts" and broken["counts"] == {"missing": 1, "incompatible": 1, "unsupported": 0}
    assert _dst_real_json(base[:-1], 0) == broken
    code, output, errors = _capture(lambda: main(("--python", str(python))))
    assert code == 0 and errors == "" and "Verifier pip check: conflicts (measured)" in output
    assert "missing: 'alpha' '1.0' requires 'beta'" in output
    missing = str(root / "absent" / "python")
    gone = _dst_real_json(("--python", missing, "--json", "--strict"), 1)
    assert gone["status"] == "interpreter_unavailable" and "FileNotFoundError" in gone["detail"]


def _dst_cli(root: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and "--python" in output and "--timeout" in output and errors == ""
    for argv in (("--timeout", "0"), ("--timeout", "-1"), ("--timeout", "nan"), ("--timeout", "inf"),
                 ("--timeout", "x"), ("--timeout", "3601"), ("--python", ""), ("--python",)):
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    parser = build_parser()
    args = parser.parse_args(())
    assert args.python == sys.executable and args.timeout == DEFAULT_TIMEOUT_SECONDS
    assert args.out is None and not args.json and not args.strict
    blocker = root / "blocker"
    blocker.write_text("", encoding="utf-8")
    args = parser.parse_args(("--json", "--out", str(blocker / "report.json")))
    steps, _ = _dst_scenarios()["clean"]
    code, output, errors = _capture(lambda: _execute(parser, args, _dst_runner(steps, [])))
    assert code == 2 and output == "" and "cannot write" in errors
    args = parser.parse_args(("--json", "--strict"))
    for name, expected_code in (("clean", 0), ("missing", 1), ("run_no_pip", 1), ("check_timeout", 1)):
        steps, status = _dst_scenarios()[name]
        code, output, errors = _capture(lambda steps=steps: _execute(parser, args, _dst_runner(steps, [])))
        assert code == expected_code and errors == "" and json.loads(output)["status"] == status


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    assert canon(_dst_fixed()) == canon(_dst_fixed())
    for seed in (0, 1, 7, 1729):
        assert _dst_random(seed, 48) == _dst_random(seed, 48)
    _dst_cli(root)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        _dst_real(Path(temporary))


if __name__ == "__main__":
    raise SystemExit(main())
