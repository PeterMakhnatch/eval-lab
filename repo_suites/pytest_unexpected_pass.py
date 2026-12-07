from __future__ import annotations

import argparse
import errno
import json
import math
import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

from .rt_common import canon

SCHEMA, PHASES = 1, ("fail", "pass")
DEFAULT_TIMEOUT, MIN_TIMEOUT, MAX_TIMEOUT = 30.0, 0.05, 600.0
MAX_OUTPUT, MAX_DETAIL, MAX_CASE_BYTES, MAX_CASE_LINES = 4096, 180, 64 * 1024, 2_000
MAX_CONFIG_BYTES, MAX_ADDOPTS, MAX_ARGV, MAX_NODE, MAX_SCAN = 256 * 1024, 32, 48, 300, 4_000
WORK_PREFIX, CANARY_FILE = ".pytest-unexpected-pass-", "test_marked_failing_case.py"
RESULT_NAME = "rs_xfail_probe_result.json"
FORCE_ENV, RESULT_ENV, ADDOPTS_ENV = "RS_XFAIL_FORCE_PASS", "RS_XFAIL_PROBE_RESULT", "PYTEST_ADDOPTS"
REASON, NODE_SUFFIX = "marked failing case", "::test_marked_failing_case"
CONFIG_NAMES = ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
FALSE_TOKENS = frozenset({"0", "false", "no", "off"})
OUTCOMES = frozenset({"passed", "failed", "skipped"})
ROW_KEYS = frozenset({"outcome", "xfail", "wasxfail", "nodeid"})
PHASE_KEYS = frozenset({"phase", "exit", "outcome", "xfail", "wasxfail", "nodeid", "status", "cause", "detail"})
STATUSES = frozenset({
    "strict", "lenient", "rejected_xfail", "not_xfailed", "not_failing", "not_unexpected_pass",
    "unmeasured", "pytest_missing", "launch_failed",
})
MISSING_TEXT = "No module named pytest"
STRICT_KEY = re.compile(r"(?i)xfail_strict\s*=\s*([^\s#]+)")
Runner = Callable[[Sequence[str], Path, Mapping[str, str], float], tuple[int | None, str]]
CANARY = (
    "import os\n\nimport pytest\n\n@pytest.mark.xfail(reason=\"marked failing case\")\n"
    "def test_marked_failing_case():\n    assert os.environ.get(\"RS_XFAIL_FORCE_PASS\") != \"1\"\n"
)
PLUGIN = (
    "import json\nimport os\nfrom pathlib import Path\n"
    "def _forced_pass():\n    return None\n"
    "def pytest_collection_modifyitems(items):\n"
    "    if os.environ.get(\"RS_XFAIL_FORCE_PASS\") != \"1\":\n        return\n"
    "    index = 0\n    while index < len(items):\n        assert index < 64\n"
    "        items[index].obj = _forced_pass\n        index += 1\n"
    "def pytest_runtest_logreport(report):\n    if report.when != \"call\":\n        return\n"
    "    raw = os.environ.get(\"RS_XFAIL_PROBE_RESULT\")\n    if not raw:\n        return\n"
    "    target = Path(raw)\n    rows = json.loads(target.read_text()) if target.is_file() else []\n"
    "    if not isinstance(rows, list) or len(rows) >= 8:\n        return\n"
    "    marked = hasattr(report, \"wasxfail\")\n"
    "    rows.append({\"outcome\": report.outcome, \"xfail\": marked, "
    "\"wasxfail\": report.wasxfail if marked else None, \"nodeid\": report.nodeid})\n"
    "    target.write_text(json.dumps(rows))\n"
)


class Ops(NamedTuple):
    run: Runner
    environ: Mapping[str, str]


def _timeout(raw: str) -> float:
    message = f"must be a finite number in [{MIN_TIMEOUT}, {MAX_TIMEOUT}]"
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not math.isfinite(value) or not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(message)
    return value


def _addopts(raw: str) -> tuple[str, ...]:
    try:
        words = tuple(shlex.split(raw))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"cannot split addopts: {exc}") from exc
    if len(words) > MAX_ADDOPTS:
        raise argparse.ArgumentTypeError(f"addopts exceeds {MAX_ADDOPTS} words")
    return words


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.pytest_unexpected_pass",
        description=(
            "Probe a pytest gate for strict xfail. Accept a marked failing case, and "
            "require a nonzero exit when that same case starts passing."
        ),
        epilog="Exit codes: 0 report written, 1 finding with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="directory whose pytest config is the gate")
    parser.add_argument("--case", type=Path, help="marked failing pytest module; default plants a canary")
    parser.add_argument("--config", type=Path, help="pytest config file; default: discover under --root")
    parser.add_argument("--python", default=sys.executable, help="interpreter that runs python -m pytest")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS")
    parser.add_argument("--addopts", type=_addopts, default=(), help="extra pytest arguments that belong to the gate")
    parser.add_argument("--work", type=Path, default=Path(tempfile.gettempdir()), help="directory for the disposable probe")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the gate requires strict xfail")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _bool_token(raw: str) -> bool | None:
    value = raw.strip().strip("\"'").strip(",").lower()
    if value in TRUE_TOKENS:
        return True
    return False if value in FALSE_TOKENS else None


def _read_bounded(path: Path, limit: int) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        return None


def _file_strict(text: str) -> bool | None:
    strict = False
    seen = False
    lines = text.splitlines()
    assert len(lines) <= MAX_SCAN
    for index, line in enumerate(lines):
        assert index < MAX_SCAN
        match = STRICT_KEY.search(line.split("#", 1)[0])
        if match is None:
            continue
        token = _bool_token(match.group(1))
        if token is None:
            return None
        strict, seen = token, True
    return strict if seen else False


def _apply_word(strict: bool, word: str, nxt: str | None) -> tuple[bool, int]:
    if word == "--strict-xfail":
        return True, 1
    token = None
    step = 1
    if word in {"-o", "--override-ini"} and nxt is not None:
        token, step = nxt, 2
    elif word.startswith("--override-ini="):
        token = word.split("=", 1)[1]
    elif word.startswith("-o") and word != "-o":
        token = word[2:]
    if token is None:
        return strict, step
    key, sep, value = token.partition("=")
    parsed = _bool_token(value) if sep == "=" and key.strip() == "xfail_strict" else None
    return (strict if parsed is None else parsed), step


def _apply_cli(strict: bool, args: Sequence[str]) -> bool:
    assert len(args) <= MAX_ADDOPTS
    index = 0
    while index < len(args):
        nxt = args[index + 1] if index + 1 < len(args) else None
        strict, step = _apply_word(strict, args[index], nxt)
        index += step
        assert step > 0 and index <= len(args)
    return strict


def _declared_strict(config: Path | None, addopts: Sequence[str], environ: Mapping[str, str]) -> bool | None:
    if config is None:
        base: bool | None = False
    else:
        text = _read_bounded(config, MAX_CONFIG_BYTES)
        base = None if text is None else _file_strict(text)
    if base is None:
        return None
    try:
        inherited = tuple(shlex.split(environ.get(ADDOPTS_ENV, "")))
    except ValueError as exc:
        raise ValueError(f"cannot split {ADDOPTS_ENV}: {exc}") from exc
    if len(inherited) > MAX_ADDOPTS or len(addopts) > MAX_ADDOPTS:
        raise ValueError(f"addopts exceeds {MAX_ADDOPTS} words")
    return _apply_cli(_apply_cli(base, inherited), addopts)


def _discover_config(root: Path) -> Path | None:
    found = [root / name for name in CONFIG_NAMES if (root / name).is_file() and not (root / name).is_symlink()]
    assert len(found) <= len(CONFIG_NAMES)
    return found[0] if found else None


def _case_marks(text: str) -> tuple[bool, bool]:
    marked = forced = False
    lines = text.splitlines()
    assert len(lines) <= MAX_CASE_LINES
    for index, line in enumerate(lines):
        assert index < MAX_CASE_LINES
        code = line.split("#", 1)[0]
        marked = marked or "pytest.mark.xfail" in code or "mark.xfail" in code
        compact = code.replace(" ", "")
        forced = forced or "strict=True" in compact or "strict=true" in compact or "strict=1" in compact
    return marked, forced


def _read_case(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.suffix != ".py":
        raise ValueError(f"case is not a python file: {path}")
    text = _read_bounded(path, MAX_CASE_BYTES)
    if text is None or len(text.splitlines()) > MAX_CASE_LINES:
        raise ValueError(f"case is unreadable or too large: {path}")
    marked, forced = _case_marks(text)
    if not marked:
        raise ValueError(f"case is not marked xfail: {path}")
    if forced:
        raise ValueError(f"case sets strict on the xfail mark: {path}")
    return text


def _publish(cwd: Path, env: Mapping[str, str], outcome: str, wasxfail: str | None, nodeid: str) -> None:
    saved = os.environ.get(RESULT_ENV)
    os.environ[RESULT_ENV] = env[RESULT_ENV]
    report = SimpleNamespace(when="call", outcome=outcome, nodeid=nodeid)
    if wasxfail is not None:
        report.wasxfail = wasxfail
    try:
        runpy.run_path(str(cwd / "conftest.py"))["pytest_runtest_logreport"](report)
    finally:
        if saved is None:
            os.environ.pop(RESULT_ENV, None)
        else:
            os.environ[RESULT_ENV] = saved
    assert (cwd / RESULT_NAME).is_file()


def _flags_from_argv(argv: Sequence[str]) -> tuple[Path | None, tuple[str, ...]]:
    config: Path | None = None
    flags: list[str] = []
    index = 0
    while index < len(argv) - 1:
        word = argv[index]
        if word == "-c" and index + 1 < len(argv):
            config = Path(argv[index + 1])
            index += 2
        elif word in {"-o", "--override-ini"} and index + 1 < len(argv):
            flags.extend((word, argv[index + 1]))
            index += 2
        elif word == "--strict-xfail" or word.startswith("--override-ini=") or word.startswith("-o") and word != "-o":
            flags.append(word)
            index += 1
        else:
            index += 1
        assert index <= MAX_ARGV
    return config, tuple(flags)


def _simulate(argv: Sequence[str], cwd: Path, env: Mapping[str, str]) -> tuple[int, str]:
    config, flags = _flags_from_argv(argv)
    strict = _declared_strict(config, flags, env)
    if strict is None:
        return 4, "unreadable config"
    case = Path(argv[-1])
    text = case.read_text(encoding="utf-8")
    assert _case_marks(text) == (True, False)
    assert "assert False" in text or FORCE_ENV in text
    node = f"{case.name}{NODE_SUFFIX}" if case.name == CANARY_FILE else case.name
    if env.get(FORCE_ENV) != "1":
        _publish(cwd, env, "skipped", REASON, node)
        return 0, "xfail"
    if strict:
        _publish(cwd, env, "failed", REASON, node)
        return 1, "strict xpass"
    _publish(cwd, env, "passed", REASON, node)
    return 0, "lenient xpass"


def _argv(python: str, case_file: Path, rootdir: Path, config: Path | None, addopts: Sequence[str]) -> tuple[str, ...]:
    head = [python, "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider", "--rootdir", str(rootdir)]
    if config is not None:
        head.extend(("-c", str(config)))
    head.extend(addopts)
    head.append(str(case_file))
    assert 4 <= len(head) <= MAX_ARGV
    return tuple(head)


def _plant(directory: Path, case: Path | None) -> tuple[Path, str]:
    assert not directory.exists()
    directory.mkdir()
    text, name = (CANARY, CANARY_FILE) if case is None else (_read_case(case), "case_under_probe.py")
    node = f"{CANARY_FILE}{NODE_SUFFIX}" if case is None else name
    (directory / name).write_text(text, encoding="utf-8")
    (directory / "conftest.py").write_text(PLUGIN, encoding="utf-8")
    return directory / name, node


def _run_real(argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int | None, str]:
    assert argv and timeout > 0 and cwd.is_dir()
    try:
        done = subprocess.run(
            list(argv), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raw = exc.output if isinstance(exc.output, bytes) else b""
        return None, raw[-MAX_OUTPUT:].decode("utf-8", "replace")
    return done.returncode, done.stdout[-MAX_OUTPUT:].decode("utf-8", "replace")


REAL_OPS = Ops(_run_real, os.environ)


def _detail(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    assert len(lines) <= 512
    return ascii(lines[-1])[1:-1][:MAX_DETAIL] if lines else ""


def _phase_row(
    phase: str, exit_code: int | None, outcome: str | None, xfail: bool | None, wasxfail: str | None,
    nodeid: str | None, status: str, cause: str | None, detail: str,
) -> dict[str, Any]:
    row = {
        "phase": phase, "exit": exit_code, "outcome": outcome, "xfail": xfail, "wasxfail": wasxfail,
        "nodeid": nodeid, "status": status, "cause": cause, "detail": detail,
    }
    assert phase in PHASES and set(row) == PHASE_KEYS
    return row


def _load_result(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file() or path.is_symlink():
        return None, "missing_result"
    raw = path.read_bytes()
    if len(raw) > 4096:
        return None, "oversize_result"
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None, "garbage_result"
    if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
        return None, "multiple_tests" if isinstance(payload, list) and len(payload) > 1 else "garbage_result"
    row = payload[0]
    wasxfail, outcome, nodeid = row.get("wasxfail"), row.get("outcome"), row.get("nodeid")
    bad = set(row) != ROW_KEYS or outcome not in OUTCOMES or type(row.get("xfail")) is not bool
    bad = bad or not isinstance(nodeid, str) or not nodeid or len(nodeid) > MAX_NODE
    bad = bad or (wasxfail is not None and (not isinstance(wasxfail, str) or len(wasxfail) > MAX_DETAIL))
    if bad or row.get("xfail") != (wasxfail is not None):
        return None, "garbage_result"
    return row, None


def _classify(phase: str, code: int, result: dict[str, Any] | None, problem: str | None, detail: str) -> dict[str, Any]:
    if problem is not None or result is None:
        cause = f"exit_{code}" if problem == "missing_result" and code not in (0, 1) else (problem or "missing_result")
        return _phase_row(phase, code, None, None, None, None, "unmeasured", cause, detail)
    outcome, xfail = result["outcome"], result["xfail"]
    if phase == "fail" and code == 0 and xfail and outcome == "skipped":
        status, cause = "accepted", None
    elif phase == "fail" and code == 0 and xfail and outcome == "passed":
        status, cause = "not_failing", "unexpected_pass"
    elif phase == "fail" and code == 0 and not xfail:
        status, cause = "not_xfailed", "passed_without_xfail"
    elif phase == "fail" and xfail and code != 0:
        status, cause = "rejected", "nonzero_exit"
    elif phase == "pass" and xfail and outcome == "failed" and code != 0:
        status, cause = "rejected_pass", None
    elif phase == "pass" and xfail and outcome == "passed" and code == 0:
        status, cause = "accepted_pass", "xpass_exit_zero"
    elif phase == "pass" and not xfail:
        status, cause = "not_unexpected_pass", "not_xfail"
    else:
        status, cause = "unmeasured", f"exit_{code}"
    return _phase_row(phase, code, outcome, xfail, result["wasxfail"], result["nodeid"], status, cause, detail)


def _phase(phase: str, argv: Sequence[str], cwd: Path, timeout: float, ops: Ops) -> dict[str, Any]:
    assert phase in PHASES
    result_path = cwd / RESULT_NAME
    if result_path.exists():
        result_path.unlink()
    env = {key: value for key, value in ops.environ.items() if key != FORCE_ENV}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env[RESULT_ENV] = str(result_path)
    if phase == "pass":
        env[FORCE_ENV] = "1"
    try:
        code, output = ops.run(argv, cwd, env, timeout)
    except OSError as exc:
        name = errno.errorcode.get(exc.errno or 0, "UNKNOWN")
        return _phase_row(phase, None, None, None, None, None, "launch_failed", name, name)
    detail = _detail(output)
    if code is None:
        return _phase_row(phase, None, None, None, None, None, "timeout", "timeout", detail)
    if MISSING_TEXT in output:
        return _phase_row(phase, code, None, None, None, None, "pytest_missing", "pytest_missing", detail)
    return _classify(phase, code, *_load_result(result_path), detail)


def _verdict(fail: Mapping[str, Any], passed: Mapping[str, Any]) -> tuple[str, str | None]:
    if "pytest_missing" in (fail["status"], passed["status"]):
        return "pytest_missing", "pytest_missing"
    if "launch_failed" in (fail["status"], passed["status"]):
        return "launch_failed", fail["cause"] if fail["status"] == "launch_failed" else passed["cause"]
    mapped = {"rejected": "rejected_xfail", "not_xfailed": "not_xfailed", "not_failing": "not_failing"}
    if fail["status"] != "accepted":
        return mapped.get(fail["status"], "unmeasured"), fail["cause"]
    if passed["status"] == "rejected_pass":
        return "strict", None
    if passed["status"] == "accepted_pass":
        return "lenient", "xpass_exit_zero"
    if passed["status"] == "not_unexpected_pass":
        return "not_unexpected_pass", passed["cause"]
    return "unmeasured", passed["cause"]


def build_report(
    root: Path, case: Path | None, python: str, timeout: float, addopts: Sequence[str],
    config: Path | None, work: Path, ops: Ops = REAL_OPS,
) -> dict[str, Any]:
    if not root.is_dir() or not work.is_dir() or not python or not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        raise ValueError("root, python, timeout, or work is invalid")
    if config is not None and (config.is_symlink() or not config.is_file()):
        raise ValueError(f"config is not a file: {config}")
    chosen = config if config is not None else _discover_config(root)
    declared = _declared_strict(chosen, addopts, ops.environ)
    base = Path(tempfile.mkdtemp(prefix=WORK_PREFIX, dir=work))
    try:
        case_file, node = _plant(base / "gate", case)
        argv = _argv(python, case_file, base / "gate", chosen, addopts)
        failed = _phase("fail", argv, base / "gate", timeout, ops)
        if failed["status"] == "accepted":
            passed = _phase("pass", argv, base / "gate", timeout, ops)
        else:
            passed = _phase_row("pass", None, None, None, None, None, "not_run", failed["cause"] or failed["status"], "")
        phases = [failed, passed]
    finally:
        shutil.rmtree(base, ignore_errors=True)
    status, cause = _verdict(phases[0], phases[1])
    assert status in STATUSES and [row["phase"] for row in phases] == list(PHASES)
    return {
        "schema": SCHEMA, "ok": status == "strict", "status": status, "cause": cause, "root": str(root),
        "config": None if chosen is None else str(chosen), "case": "canary" if case is None else str(case),
        "nodeid": node, "declared_strict": declared, "timeout_seconds": timeout, "phases": phases,
        "cleaned": not base.exists(),
    }


def format_text(report: Mapping[str, Any]) -> str:
    phases = report["phases"]
    assert len(phases) == len(PHASES)
    lines = [
        f"Pytest unexpected-pass probe: status={report['status']} cause={report['cause'] or '-'} "
        f"{'PASS' if report['ok'] else 'FAIL'}",
        f"root={report['root']} config={report['config'] or '-'} case={report['case']} "
        f"declared_strict={report['declared_strict']} cleaned={report['cleaned']}",
    ]
    for row in phases:
        lines.append(
            f"{row['phase']}: {row['status']} exit={row['exit']} outcome={row['outcome'] or '-'} "
            f"xfail={row['xfail']} cause={row['cause'] or '-'}"
        )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(bool(args.strict) and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(
            args.root, args.case, args.python, args.timeout, args.addopts, args.config, args.work, REAL_OPS,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return _emit(args, report)


def run_dst(root: Path) -> None:
    from . import _sim_platform

    _sim_platform._check_pytest_unexpected_pass(root)


if __name__ == "__main__":
    raise SystemExit(main())
