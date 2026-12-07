from __future__ import annotations

import argparse
import json
import math
import os
import random
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any

from .rt_common import canon

SCHEMA = 1
MAX_GATES = 16
MAX_GATE_TOKENS = 256
MAX_CLAUSES = 8
MAX_FIXTURES = 64
MAX_TREE_ENTRIES = 512
MAX_TREE_BYTES = 8 * 1024 * 1024
MAX_MARKER_BYTES = 64 * 1024
MAX_DIAGNOSTIC = 160
MAX_TIMEOUT = 60.0
DEFAULT_TIMEOUT = 10.0
EXIT_MASKED = 1
EXIT_UNMEASURED = 3
FIND_NAMES = ("find", "gfind")
EXEC_ACTIONS = ("-exec", "-execdir")
EXPRESSION_STARTS = ("(", ")", "!", ",")
UNMEASURED = ("checker-not-run", "unattributed", "timeout")
UNSUPPORTED = {
    **dict.fromkeys(("-ok", "-okdir"), "it prompts before it runs the checker"),
    **dict.fromkeys(("-fprint", "-fprint0", "-fprintf", "-fls"), "it writes a file outside the probe"),
    "-delete": "it changes the disposable tree between runs",
    "-files0-from": "it reads start paths from a file",
}
Runner = Callable[[Sequence[str], Path, float], tuple[int | None, str]]


@dataclass(frozen=True)
class Clause:
    start: int
    end: int
    action: str
    terminator: str
    command: str


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number in (0, {MAX_TIMEOUT:g}]") from exc
    if not (math.isfinite(value) and 0 < value <= MAX_TIMEOUT):
        raise argparse.ArgumentTypeError(f"must be a number in (0, {MAX_TIMEOUT:g}]")
    return value


def _exit_code(raw: str) -> int:
    if not (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= 255):
        raise argparse.ArgumentTypeError("must be an integer from 1 to 255")
    return int(raw)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_find_exec_status",
        description="Run a find -exec gate in a disposable tree with a failing checker injected "
        "into each -exec clause, and report the clauses whose gate still exits 0.",
        epilog="A zero gate status is flagged only when the injected checker recorded at least "
        "1 invocation. A clause is unmeasured when its checker never ran, when the gate also "
        "fails with passing checkers, or when find timed out. With --strict: exit 1 on a masked "
        "checker status, exit 3 when nothing is masked but a clause is unmeasured.",
    )
    parser.add_argument("--gate", action="append", required=True, metavar="COMMAND",
                        help="one find command line with -exec or -execdir; repeatable")
    parser.add_argument("--tree", type=Path, help="directory to copy into the disposable tree")
    parser.add_argument("--fixture", action="append", default=[], metavar="PATH",
                        help="empty file to create in the disposable tree; repeatable")
    parser.add_argument("--exit-code", type=_exit_code, default=1, metavar="N",
                        help="exit status of the injected checker, 1 to 255")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help=f"seconds for each find run, in (0, {MAX_TIMEOUT:g}]")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 on a masked checker status, 3 on an unmeasured clause")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _clauses(argv: Sequence[str]) -> tuple[Clause, ...]:
    assert len(argv) <= MAX_GATE_TOKENS
    clauses: list[Clause] = []
    index = 1
    while index < len(argv):
        action = argv[index]
        if action not in EXEC_ACTIONS:
            index += 1
            continue
        end = next(
            (pos for pos in range(index + 1, len(argv))
             if argv[pos] == ";" or (argv[pos] == "+" and argv[pos - 1] == "{}")),
            None,
        )
        if end is None or end == index + 1:
            raise ValueError(f"{action} needs a command and a ';' or '{{}} +' terminator")
        clauses.append(Clause(index, end, action, argv[end], shlex.join(argv[index + 1:end])))
        index = end + 1
    if len(clauses) > MAX_CLAUSES:
        raise ValueError(f"expected at most {MAX_CLAUSES} -exec clauses in a gate")
    return tuple(clauses)


def _check_start_paths(argv: Sequence[str]) -> None:
    index = 1
    while index < len(argv) and argv[index] in ("-H", "-L", "-P"):
        index += 1
    for token in argv[index:]:
        if token.startswith("-") or token in EXPRESSION_STARTS:
            break
        path = PurePosixPath(token)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"start path must stay inside the disposable tree: {token}")


def _parse_gate(text: str) -> tuple[tuple[str, ...], tuple[Clause, ...]]:
    try:
        argv = tuple(shlex.split(text))
    except ValueError as exc:
        raise ValueError(f"cannot split gate {text!r}: {exc}") from exc
    if not argv or PurePosixPath(argv[0]).name not in FIND_NAMES:
        raise ValueError(f"gate must be one find command: {text!r}")
    if len(argv) > MAX_GATE_TOKENS:
        raise ValueError(f"gate exceeds {MAX_GATE_TOKENS} tokens")
    _check_start_paths(argv)
    clauses = _clauses(argv)
    if not clauses:
        raise ValueError(f"gate has no -exec or -execdir clause: {text!r}")
    inside = {pos for clause in clauses for pos in range(clause.start + 1, clause.end)}
    for pos, token in enumerate(argv):
        if pos not in inside and token in UNSUPPORTED:
            raise ValueError(f"{token} is not supported: {UNSUPPORTED[token]}")
    return argv, clauses


def _inject(argv: Sequence[str], clauses: Sequence[Clause], stubs: Sequence[Path]) -> list[str]:
    result: list[str] = []
    cursor = 0
    for clause, stub in zip(clauses, stubs, strict=True):
        result.extend(argv[cursor:clause.start])
        result.extend((clause.action, str(stub), "{}", clause.terminator))
        cursor = clause.end + 1
    result.extend(argv[cursor:])
    assert sum(token in EXEC_ACTIONS for token in result) >= len(clauses)
    return result


def _marker(stub: Path) -> Path:
    return stub.with_name(stub.name + ".ran")


def _write_stub(stub: Path, code: int) -> None:
    assert 0 <= code <= 255 and stub.is_absolute() and not _marker(stub).exists()
    marker = shlex.quote(str(_marker(stub)))
    stub.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$#\" >> {marker}\nexit {code}\n", encoding="utf-8"
    )
    stub.chmod(0o700)


def _invocations(stub: Path) -> tuple[int, int]:
    try:
        with _marker(stub).open("rb") as stream:
            data = stream.read(MAX_MARKER_BYTES)
    except FileNotFoundError:
        return 0, 0
    counts = [int(line) for line in data.split(b"\n")[:-1] if line.isdigit()]
    return len(counts), sum(counts)


def _run_find(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, str]:
    assert argv and cwd.is_dir() and 0 < timeout <= MAX_TIMEOUT
    try:
        done = subprocess.run(
            list(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return None, ""
    return done.returncode, done.stderr.decode("utf-8", "replace")


def _diagnostic(text: str, workspace: Path) -> str:
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return line.replace(str(workspace), "<probe>")[:MAX_DIAGNOSTIC]


def _run_case(
    argv: Sequence[str], clauses: Sequence[Clause], failing: int | None, exit_code: int,
    workspace: Path, label: str, timeout: float, runner: Runner,
) -> tuple[int | None, str, list[tuple[int, int]]]:
    assert failing is None or 0 <= failing < len(clauses)
    stubs = [workspace / "bin" / f"{label}-{index}" for index in range(len(clauses))]
    for index, stub in enumerate(stubs):
        _write_stub(stub, exit_code if index == failing else 0)
    status, stderr = runner(_inject(argv, clauses, stubs), workspace / "tree", timeout)
    assert status is None or type(status) is int
    return status, _diagnostic(stderr, workspace), [_invocations(stub) for stub in stubs]


def _verdict(status: int | None, invocations: int, control_status: int | None) -> str:
    assert invocations >= 0
    if status is None:
        return "timeout"
    if invocations == 0:
        return "checker-not-run"
    if status == 0:
        return "masked"
    return "propagated" if control_status == 0 else "unattributed"


def _probe_gate(
    argv: Sequence[str], clauses: Sequence[Clause], number: int, workspace: Path,
    exit_code: int, timeout: float, runner: Runner,
) -> dict[str, Any]:
    assert 0 < len(clauses) <= MAX_CLAUSES and 1 <= exit_code <= 255
    control_status, control_note, control_runs = _run_case(
        argv, clauses, None, exit_code, workspace, f"gate{number}-control", timeout, runner
    )
    rows: list[dict[str, Any]] = []
    for index, clause in enumerate(clauses):
        status, note, runs = _run_case(
            argv, clauses, index, exit_code, workspace, f"gate{number}-fail{index}", timeout, runner
        )
        invocations, arguments = runs[index]
        rows.append({
            "clause": index, "action": clause.action, "terminator": clause.terminator,
            "command": clause.command, "gate_status": status, "checker_invocations": invocations,
            "checker_arguments": arguments, "control_invocations": control_runs[index][0],
            "verdict": _verdict(status, invocations, control_status), "diagnostic": note,
        })
    return {
        "gate": shlex.join(argv), "control_status": control_status,
        "control_diagnostic": control_note, "clauses": rows,
    }


def _copy_tree(source: Path, target: Path, limit: int = MAX_TREE_ENTRIES) -> tuple[int, int]:
    if not source.is_dir():
        raise ValueError(f"not a directory: {source}")
    entries = size = files = skipped = 0
    for current, dirs, names in os.walk(source):
        dirs.sort()
        entries += len(dirs) + len(names)
        if entries > limit:
            raise ValueError(f"{source} exceeds {limit} entries")
        base = target / Path(current).relative_to(source)
        base.mkdir(parents=True, exist_ok=True)
        skipped += sum(Path(current, name).is_symlink() for name in dirs)
        for name in sorted(names):
            path = Path(current, name)
            if path.is_symlink() or not path.is_file():
                skipped += 1
                continue
            size += path.stat().st_size
            if size > MAX_TREE_BYTES:
                raise ValueError(f"{source} exceeds {MAX_TREE_BYTES} bytes")
            shutil.copy2(path, base / name)
            files += 1
    return files, skipped


def _add_fixtures(tree: Path, fixtures: Sequence[str]) -> int:
    assert len(fixtures) <= MAX_FIXTURES
    created = 0
    for raw in fixtures:
        rel = PurePosixPath(raw)
        if not rel.name or rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"fixture must be a relative path inside the tree: {raw!r}")
        path = tree / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        created += not path.exists()
        path.touch()
    return created


def _summarize(gates: list[dict[str, Any]], files: int, skipped: int) -> dict[str, Any]:
    findings = [
        {
            "gate": number,
            "clause": row["clause"],
            "code": "masked-checker-status",
            "detail": f"{row['action']} with terminator {row['terminator']} left gate status 0 "
            f"after the injected checker failed in {row['checker_invocations']} invocation(s)",
        }
        for number, gate in enumerate(gates) for row in gate["clauses"] if row["verdict"] == "masked"
    ]
    verdicts = [row["verdict"] for gate in gates for row in gate["clauses"]]
    unmeasured = sum(verdict in UNMEASURED for verdict in verdicts)
    propagated = verdicts.count("propagated")
    assert len(findings) + propagated + unmeasured == len(verdicts)
    return {
        "schema": SCHEMA, "ok": not findings, "measured": unmeasured == 0,
        "clauses_checked": len(verdicts), "masked": len(findings), "propagated": propagated,
        "unmeasured": unmeasured, "tree_files": files, "skipped_entries": skipped,
        "gates": gates, "findings": findings,
    }


def build_report(
    gates: Sequence[str], tree: Path | None = None, fixtures: Sequence[str] = (),
    exit_code: int = 1, timeout: float = DEFAULT_TIMEOUT, runner: Runner = _run_find,
    root: Path | None = None,
) -> dict[str, Any]:
    assert 1 <= exit_code <= 255 and math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    if not 0 < len(gates) <= MAX_GATES:
        raise ValueError(f"expected 1 to {MAX_GATES} gates")
    if len(fixtures) > MAX_FIXTURES:
        raise ValueError(f"expected at most {MAX_FIXTURES} fixtures")
    parsed = [_parse_gate(text) for text in gates]
    if tree is None and not fixtures:
        raise ValueError("expected --tree or --fixture to fill the disposable tree")
    with tempfile.TemporaryDirectory(prefix="rs-find-exec-", dir=root) as raw:
        workspace = Path(raw).resolve()
        (workspace / "bin").mkdir()
        (workspace / "tree").mkdir()
        files, skipped = (0, 0) if tree is None else _copy_tree(tree, workspace / "tree")
        files += _add_fixtures(workspace / "tree", fixtures)
        rows = [
            _probe_gate(argv, clauses, number, workspace, exit_code, timeout, runner)
            for number, (argv, clauses) in enumerate(parsed)
        ]
    return _summarize(rows, files, skipped)


def format_text(report: dict[str, Any]) -> str:
    lines: list[str] = []
    for number, gate in enumerate(report["gates"]):
        lines.append(f"gate={number} control_status={gate['control_status']} command={gate['gate']}")
        for row in gate["clauses"]:
            lines.append(
                f"  clause={row['clause']} action={row['action']} terminator={row['terminator']} "
                f"verdict={row['verdict']} gate_status={row['gate_status']} "
                f"checker_invocations={row['checker_invocations']} command={row['command']}"
            )
    lines.append(
        f"ok={report['ok']} measured={report['measured']} "
        f"clauses_checked={report['clauses_checked']} masked={report['masked']} "
        f"propagated={report['propagated']} unmeasured={report['unmeasured']}"
    )
    return "\n".join(lines)


def _exit_status(report: dict[str, Any], strict: bool) -> int:
    if not strict:
        return 0
    if report["masked"]:
        return EXIT_MASKED
    return EXIT_UNMEASURED if report["unmeasured"] else 0


def _execute(args: argparse.Namespace, runner: Runner, root: Path | None = None) -> int:
    report = build_report(
        args.gate, tree=args.tree, fixtures=args.fixture, exit_code=args.exit_code,
        timeout=args.timeout, runner=runner, root=root,
    )
    text = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(text)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text + "\n", encoding="utf-8")
    return _exit_status(report, args.strict)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _execute(args, _run_find)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


DST_GATE = "find . -name '*.py' -exec python -m py_compile {} ';'"
DST_FIXTURES = ("a.py", "b.py", "pkg/c.py", "notes.txt")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _stub_paths(argv: Sequence[str]) -> list[Path]:
    return [Path(argv[pos + 1]) for pos in range(len(argv) - 1) if argv[pos] in EXEC_ACTIONS]


def _scripted(plan: Sequence[tuple[int | None, int]]) -> Runner:
    steps = iter(plan)

    def run(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, str]:
        assert cwd.is_dir() and timeout > 0
        status, invocations = next(steps)
        for stub in _stub_paths(argv):
            assert stub.is_file()
            if invocations:
                _marker(stub).write_text("1\n" * invocations, encoding="utf-8")
        return status, ""

    return run


def _dst_real(base: Path) -> None:
    gates = (
        DST_GATE,
        "find . -name '*.py' -exec python -m py_compile {} +",
        "find . -name '*.rs' -exec rustfmt --check {} ';'",
        "find . -type f -name '*.py' -exec lint {} ';' -exec fmt --check {} ';'",
    )
    report = build_report(gates, fixtures=DST_FIXTURES, exit_code=7, root=base)
    assert canon(report) == canon(build_report(gates, fixtures=DST_FIXTURES, exit_code=7, root=base))
    rows = [
        [(row["verdict"], row["gate_status"], row["checker_invocations"]) for row in gate["clauses"]]
        for gate in report["gates"]
    ]
    assert rows[0] == [("masked", 0, 3)] and rows[2] == [("checker-not-run", 0, 0)]
    assert rows[3] == [("masked", 0, 3), ("masked", 0, 3)]
    batch = report["gates"][1]["clauses"][0]
    assert batch["verdict"] == "propagated" and batch["gate_status"] != 0
    assert batch["terminator"] == "+" and batch["checker_arguments"] == 3
    assert [(item["gate"], item["clause"]) for item in report["findings"]] == [(0, 0), (3, 0), (3, 1)]
    assert not report["ok"] and not report["measured"] and report["tree_files"] == 4
    assert (report["masked"], report["propagated"], report["unmeasured"]) == (3, 1, 1)
    assert all(gate["control_status"] == 0 for gate in report["gates"])
    assert not list(base.glob("rs-find-exec-*"))


def _dst_faults(base: Path) -> None:
    cases = (
        ([(0, 2), (0, 0)], "checker-not-run", 0),
        ([(0, 0), (5, 0)], "checker-not-run", 0),
        ([(0, 2), (0, 2)], "masked", 1),
        ([(0, 2), (1, 2)], "propagated", 0),
        ([(1, 2), (1, 2)], "unattributed", 0),
        ([(None, 0), (1, 1)], "unattributed", 0),
        ([(0, 2), (None, 1)], "timeout", 0),
    )
    for plan, verdict, masked in cases:
        report = build_report((DST_GATE,), fixtures=("a.py",), runner=_scripted(plan), root=base)
        row = report["gates"][0]["clauses"][0]
        assert row["verdict"] == verdict, (plan, row)
        assert (row["gate_status"], row["checker_invocations"]) == plan[1]
        assert report["masked"] == len(report["findings"]) == masked
        assert report["measured"] == (verdict not in UNMEASURED)

    def blocked(argv: Sequence[str], cwd: Path, timeout: float) -> tuple[int | None, str]:
        for stub in _stub_paths(argv):
            stub.chmod(0o600)
        return _run_find(argv, cwd, timeout)

    report = build_report((DST_GATE,), fixtures=("a.py",), runner=blocked, root=base)
    row = report["gates"][0]["clauses"][0]
    assert row["verdict"] == "checker-not-run" and row["control_invocations"] == 0
    assert report["ok"] and not report["measured"] and report["findings"] == []


def _dst_sweep(base: Path, seed: int) -> None:
    rng = random.Random(seed)
    gate = "find -L src -exec lint {} ';' -o -execdir fmt --check {} +"
    for _ in range(24):
        plan = [(rng.choice((None, 0, 0, 1, 2)), rng.choice((0, 0, 1, 3))) for _ in range(3)]
        report = build_report((gate,), fixtures=("src/a.py",), runner=_scripted(plan), root=base)
        rows = report["gates"][0]["clauses"]
        assert [(row["action"], row["terminator"]) for row in rows] == [("-exec", ";"), ("-execdir", "+")]
        assert [(row["gate_status"], row["checker_invocations"]) for row in rows] == plan[1:]
        masked = [
            row["clause"] for row in rows
            if row["gate_status"] == 0 and row["checker_invocations"] > 0
        ]
        assert [item["clause"] for item in report["findings"]] == masked
        assert report["ok"] == (not masked) and report["masked"] == len(masked)
        assert all(
            plan[0][0] == 0 and row["gate_status"] and row["checker_invocations"]
            for row in rows if row["verdict"] == "propagated"
        )
        expected = 1 if masked else 3 if report["unmeasured"] else 0
        assert _exit_status(report, True) == expected and _exit_status(report, False) == 0


def _dst_tree(base: Path) -> None:
    source = base / "source"
    (source / "pkg").mkdir(parents=True)
    (source / "a.py").write_text("x = 1\n", encoding="utf-8")
    (source / "pkg" / "b.py").write_text("y = 2\n", encoding="utf-8")
    (source / "link.py").symlink_to("a.py")
    (source / "linked").symlink_to("pkg", target_is_directory=True)
    report = build_report((DST_GATE,), tree=source, fixtures=("a.py", "c.py"), root=base)
    row = report["gates"][0]["clauses"][0]
    assert row["verdict"] == "masked" and row["checker_invocations"] == 3
    assert report["tree_files"] == 3 and report["skipped_entries"] == 2
    assert sorted(path.name for path in source.iterdir()) == ["a.py", "link.py", "linked", "pkg"]
    try:
        _copy_tree(source, base / "bounded", limit=2)
    except ValueError as exc:
        assert "exceeds 2 entries" in str(exc)
    else:
        raise AssertionError("the entry bound must hold")


def _dst_usage(base: Path) -> None:
    fixture = ("--fixture", "a.py")
    cases = (
        (),
        ("--gate", DST_GATE),
        ("--gate", "grep -r TODO .", *fixture),
        ("--gate", "find /etc -exec chk {} ';'", *fixture),
        ("--gate", "find -L ../up -exec chk {} ';'", *fixture),
        ("--gate", "find . -name '*.py'", *fixture),
        ("--gate", "find . -exec chk {}", *fixture),
        ("--gate", "find . -exec ';'", *fixture),
        ("--gate", "find . -ok chk {} ';'", *fixture),
        ("--gate", "find . -exec chk {} ';' -delete", *fixture),
        ("--gate", "find . -exec 'chk {} +", *fixture),
        ("--gate", f"{base}/missing/find . -exec chk {{}} ';'", *fixture),
        ("--gate", DST_GATE, "--fixture", "../a.py"),
        ("--gate", DST_GATE, "--fixture", "/a.py"),
        ("--gate", DST_GATE, "--tree", str(base / "missing")),
        ("--gate", DST_GATE, *fixture, "--exit-code", "0"),
        ("--gate", DST_GATE, *fixture, "--exit-code", "256"),
        ("--gate", DST_GATE, *fixture, "--timeout", "0"),
        ("--gate", DST_GATE, *fixture, "--timeout", "nan"),
        ("--gate", DST_GATE, *fixture, "--timeout", "61"),
    )
    for argv in cases:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv
    code, output, errors = _capture(lambda: main(("--gate", "find . -exec rm -delete {} ';'", *fixture)))
    assert code == 0 and errors == "" and "verdict=masked" in output


def _dst_cli(base: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--gate", "--tree", "--json", "--strict", "--out"))
    masked = ("--gate", DST_GATE, "--fixture", "a.py", "--fixture", "pkg/b.py")
    code, output, errors = _capture(lambda: main((*masked, "--json")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert not report["ok"] and report["measured"] and report["masked"] == 1
    target = base / "nested" / "report.json"
    assert _capture(lambda: main((*masked, "--json", "--strict", "--out", str(target)))) == (1, "", "")
    assert target.read_text(encoding="utf-8") == output
    args = build_parser().parse_args((*masked, "--strict"))
    code, text, errors = _capture(lambda: _execute(args, _scripted([(0, 2), (0, 2)]), base))
    assert code == EXIT_MASKED and errors == "" and "verdict=masked gate_status=0" in text
    assert text.endswith("masked=1 propagated=0 unmeasured=0\n")
    code, text, errors = _capture(lambda: _execute(args, _scripted([(0, 2), (0, 0)]), base))
    assert code == EXIT_UNMEASURED and "verdict=checker-not-run gate_status=0" in text
    args.strict = False
    assert _capture(lambda: _execute(args, _scripted([(0, 2), (0, 0)]), base))[0] == 0
    batch = ("--gate", "find . -name '*.py' -exec chk {} +", "--fixture", "a.py", "--strict")
    code, text, errors = _capture(lambda: main(batch))
    assert code == 0 and errors == "" and "verdict=propagated" in text
    defaults = build_parser().parse_args(("--gate", DST_GATE))
    assert defaults.gate == [DST_GATE] and defaults.tree is None and defaults.fixture == []
    assert defaults.exit_code == 1 and defaults.timeout == DEFAULT_TIMEOUT and defaults.out is None
    assert not defaults.json and not defaults.strict


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary)
        _dst_real(base)
        _dst_faults(base)
        _dst_sweep(base, 20261207)
        _dst_tree(base)
        _dst_usage(base)
        _dst_cli(base)


if __name__ == "__main__":
    raise SystemExit(main())
