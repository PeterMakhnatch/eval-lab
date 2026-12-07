from __future__ import annotations

import argparse
import json
import math
import os
import random
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Any

from .rt_common import canon

SCHEMA = 1
MAX_GATES = 16
MAX_GATE_CHARS = 4096
MAX_FORBIDDEN_CHARS = 256
MAX_CLEAN_BYTES = 64 * 1024
MAX_TREE_ENTRIES = 512
MAX_TREE_BYTES = 4 * 1024 * 1024
MAX_DIAGNOSTIC = 160
MAX_TIMEOUT = 60.0
DEFAULT_TIMEOUT = 10.0
DEFAULT_CLEAN_TEXT = "clean line\n"
EXIT_FALSE_PASS = 1
EXIT_UNMEASURED = 3
CONTROL = "control"
FAULTS = ("planted", "missing", "dangling-link", "directory", "unreadable")
FINDING_CODES = {
    "planted": "pass-with-match",
    "missing": "pass-on-missing-file",
    "dangling-link": "pass-on-dangling-link",
    "directory": "pass-on-directory",
    "unreadable": "pass-on-unreadable-file",
}
UNMEASURED = ("timeout", "unattributed", "read-not-revoked")
Runner = Callable[[str, Path, float], tuple[int | None, str]]
ReadBlocked = Callable[[Path], bool]


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a number in (0, {MAX_TIMEOUT:g}]") from exc
    if not (math.isfinite(value) and 0 < value <= MAX_TIMEOUT):
        raise argparse.ArgumentTypeError(f"must be a number in (0, {MAX_TIMEOUT:g}]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_negative_grep",
        description="Run verifier gates that assert a forbidden string is absent from a file, "
        "in disposable trees where the file is clean, holds the string, is missing, is a "
        "dangling link, is a directory, or cannot be read.",
        epilog="A gate must exit 0 only when it read the file and found no match. Exit 0 in any "
        "other case is a false pass. A case is unmeasured when the gate timed out, when the "
        "clean control failed, or when read permission could not be revoked. With --strict: "
        "exit 1 on a false pass, exit 3 when nothing passed falsely but a case is unmeasured.",
    )
    parser.add_argument("--gate", action="append", required=True, metavar="COMMAND",
                        help="one shell command run by /bin/sh -c in the tree root; repeatable")
    parser.add_argument("--file", required=True, metavar="PATH",
                        help="relative path of the file the gates search")
    parser.add_argument("--forbidden", required=True, metavar="TEXT",
                        help="literal string the gates require to be absent")
    parser.add_argument("--tree", type=Path, help="directory to copy into each disposable tree")
    parser.add_argument("--clean-text", metavar="TEXT",
                        help="clean content of the searched file; default: the --tree copy")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help=f"seconds for each gate run, in (0, {MAX_TIMEOUT:g}]")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 on a false pass, 3 on an unmeasured case")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    return parser


def _relative(raw: str) -> str:
    rel = PurePosixPath(raw)
    if "\0" in raw or not rel.name or rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"--file must be a relative path inside the tree: {raw!r}")
    return rel.as_posix()


def _check_inputs(gates: Sequence[str], forbidden: str) -> None:
    if not 0 < len(gates) <= MAX_GATES:
        raise ValueError(f"expected 1 to {MAX_GATES} gates")
    for gate in gates:
        if not gate.strip() or "\0" in gate or len(gate) > MAX_GATE_CHARS:
            raise ValueError(f"gate must be a nonempty command of at most {MAX_GATE_CHARS} chars")
    if not 0 < len(forbidden) <= MAX_FORBIDDEN_CHARS:
        raise ValueError(f"--forbidden must have 1 to {MAX_FORBIDDEN_CHARS} chars")
    if "\n" in forbidden or "\0" in forbidden:
        raise ValueError("--forbidden must be one line without NUL")


def _load_tree(source: Path, limit: int = MAX_TREE_ENTRIES) -> tuple[dict[str, bytes], int]:
    if not source.is_dir():
        raise ValueError(f"not a directory: {source}")
    files: dict[str, bytes] = {}
    entries = size = skipped = 0
    for current, dirs, names in os.walk(source):
        dirs.sort()
        entries += len(dirs) + len(names)
        if entries > limit:
            raise ValueError(f"{source} exceeds {limit} entries")
        skipped += sum(Path(current, name).is_symlink() for name in dirs)
        for name in sorted(names):
            path = Path(current, name)
            if path.is_symlink() or not path.is_file():
                skipped += 1
                continue
            data = path.read_bytes()
            size += len(data)
            if size > MAX_TREE_BYTES:
                raise ValueError(f"{source} exceeds {MAX_TREE_BYTES} bytes")
            files[path.relative_to(source).as_posix()] = data
    assert len(files) <= limit
    return files, skipped


def _clean_files(
    files: dict[str, bytes], rel: str, forbidden: str, clean_text: str | None,
) -> dict[str, bytes]:
    parents = {parent.as_posix() for parent in PurePosixPath(rel).parents}
    if any(name in parents or name.startswith(rel + "/") for name in files):
        raise ValueError(f"tree has a file where {rel} needs a directory or the reverse")
    if clean_text is not None:
        files = {**files, rel: clean_text.encode("utf-8")}
    elif rel not in files:
        files = {**files, rel: DEFAULT_CLEAN_TEXT.encode("utf-8")}
    if len(files[rel]) > MAX_CLEAN_BYTES:
        raise ValueError(f"clean {rel} exceeds {MAX_CLEAN_BYTES} bytes")
    if forbidden.encode("utf-8") in files[rel]:
        raise ValueError(f"clean {rel} already holds the forbidden string")
    return files


def _planted(clean: bytes, forbidden: str) -> bytes:
    head = clean if not clean or clean.endswith(b"\n") else clean + b"\n"
    return head + forbidden.encode("utf-8") + b"\n"


def _read_blocked(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            stream.read(1)
    except OSError:
        return True
    return False


def _stage(
    case_dir: Path, files: Mapping[str, bytes], rel: str, case: str, forbidden: str,
    read_blocked: ReadBlocked,
) -> bool:
    assert case in (CONTROL, *FAULTS) and rel in files
    for name, data in files.items():
        if name != rel:
            (case_dir / name).parent.mkdir(parents=True, exist_ok=True)
            (case_dir / name).write_bytes(data)
    target = case_dir / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if case in (CONTROL, "unreadable"):
        target.write_bytes(files[rel])
    elif case == "planted":
        target.write_bytes(_planted(files[rel], forbidden))
    elif case == "dangling-link":
        target.symlink_to(target.name + ".absent")
    elif case == "directory":
        target.mkdir()
    if case != "unreadable":
        return True
    target.chmod(0)
    return read_blocked(target)


def _run_gate(command: str, cwd: Path, timeout: float) -> tuple[int | None, str]:
    assert command and cwd.is_dir() and 0 < timeout <= MAX_TIMEOUT
    try:
        done = subprocess.run(
            ["/bin/sh", "-c", command], cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout, check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:
        return None, ""
    return done.returncode, done.stderr.decode("utf-8", "replace")


def _diagnostic(text: str, workspace: Path) -> str:
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return line.replace(str(workspace), "<probe>")[:MAX_DIAGNOSTIC]


def _verdict(case: str, status: int | None, control: int | None, revoked: bool) -> str:
    assert case in (CONTROL, *FAULTS) and (revoked or case == "unreadable")
    if case == CONTROL:
        return "timeout" if status is None else "pass" if status == 0 else "fail"
    if not revoked:
        return "read-not-revoked"
    if status is None:
        return "timeout"
    if status == 0:
        return "false-pass"
    return "rejected" if control == 0 else "unattributed"


def _probe_gate(
    command: str, number: int, workspace: Path, files: Mapping[str, bytes], rel: str,
    forbidden: str, timeout: float, runner: Runner, read_blocked: ReadBlocked,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    control: int | None = None
    for case in (CONTROL, *FAULTS):
        case_dir = workspace / f"gate{number}-{case}"
        case_dir.mkdir()
        revoked = _stage(case_dir, files, rel, case, forbidden, read_blocked)
        status, stderr = runner(command, case_dir, timeout) if revoked else (None, "")
        assert status is None or type(status) is int
        if case == CONTROL:
            control = status
        if case == "unreadable":
            (case_dir / rel).chmod(0o600)
        rows.append({
            "case": case, "gate_status": status, "diagnostic": _diagnostic(stderr, workspace),
            "verdict": _verdict(case, status, control, revoked),
        })
    head, *cases = rows
    assert head["case"] == CONTROL and len(cases) == len(FAULTS)
    return {
        "gate": command, "references_file": rel in command, "control_status": head["gate_status"],
        "control_verdict": head["verdict"], "control_diagnostic": head["diagnostic"],
        "cases": cases,
    }


def _summarize(gates: list[dict[str, Any]], files: int, skipped: int) -> dict[str, Any]:
    findings = [
        {
            "gate": number, "case": row["case"], "code": FINDING_CODES[row["case"]],
            "detail": f"gate exited 0 in the {row['case']} case",
        }
        for number, gate in enumerate(gates) for row in gate["cases"] if row["verdict"] == "false-pass"
    ]
    verdicts = [row["verdict"] for gate in gates for row in gate["cases"]]
    unmeasured = sum(verdict in UNMEASURED for verdict in verdicts)
    rejected = verdicts.count("rejected")
    assert len(findings) + rejected + unmeasured == len(verdicts)
    control_failures = sum(gate["control_verdict"] != "pass" for gate in gates)
    return {
        "schema": SCHEMA, "ok": not findings, "measured": not (unmeasured or control_failures),
        "cases_checked": len(verdicts), "false_passes": len(findings), "rejected": rejected,
        "unmeasured": unmeasured, "control_failures": control_failures, "tree_files": files,
        "skipped_entries": skipped, "gates": gates, "findings": findings,
    }


def build_report(
    gates: Sequence[str], file: str, forbidden: str, tree: Path | None = None,
    clean_text: str | None = None, timeout: float = DEFAULT_TIMEOUT, runner: Runner = _run_gate,
    read_blocked: ReadBlocked = _read_blocked, root: Path | None = None,
) -> dict[str, Any]:
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    _check_inputs(gates, forbidden)
    rel = _relative(file)
    loaded, skipped = ({}, 0) if tree is None else _load_tree(tree)
    files = _clean_files(loaded, rel, forbidden, clean_text)
    with tempfile.TemporaryDirectory(prefix="rs-negative-grep-", dir=root) as raw:
        workspace = Path(raw).resolve()
        rows = [
            _probe_gate(gate, number, workspace, files, rel, forbidden, timeout, runner, read_blocked)
            for number, gate in enumerate(gates)
        ]
    return _summarize(rows, len(files), skipped)


def format_text(report: Mapping[str, Any]) -> str:
    lines: list[str] = []
    for number, gate in enumerate(report["gates"]):
        lines.append(
            f"gate={number} control={gate['control_verdict']} control_status={gate['control_status']} "
            f"references_file={gate['references_file']} command={gate['gate']}"
        )
        for row in gate["cases"]:
            lines.append(
                f"  case={row['case']} verdict={row['verdict']} gate_status={row['gate_status']} "
                f"diagnostic={row['diagnostic']}"
            )
    lines.append(
        f"ok={report['ok']} measured={report['measured']} cases_checked={report['cases_checked']} "
        f"false_passes={report['false_passes']} rejected={report['rejected']} "
        f"unmeasured={report['unmeasured']} control_failures={report['control_failures']}"
    )
    return "\n".join(lines)


def _exit_status(report: Mapping[str, Any], strict: bool) -> int:
    if not strict:
        return 0
    if report["false_passes"]:
        return EXIT_FALSE_PASS
    return 0 if report["measured"] else EXIT_UNMEASURED


def _execute(
    args: argparse.Namespace, runner: Runner, read_blocked: ReadBlocked = _read_blocked,
    root: Path | None = None,
) -> int:
    report = build_report(
        args.gate, args.file, args.forbidden, tree=args.tree, clean_text=args.clean_text,
        timeout=args.timeout, runner=runner, read_blocked=read_blocked, root=root,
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
        return _execute(args, _run_gate)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


DST_FILE = "src/app.py"
DST_WORD = "DEBUG_ONLY"
DST_NEGATED = f"! grep -q {DST_WORD} {DST_FILE}"
DST_SAFE = f"grep -q {DST_WORD} {DST_FILE}; test $? -eq 1"
DST_SUBST = f'test -z "$(grep {DST_WORD} {DST_FILE} 2>/dev/null)"'
DST_GUARDED = f"test -f {DST_FILE} && ! grep -q {DST_WORD} {DST_FILE}"


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _assert_staged(cwd: Path, clean: bytes) -> str:
    case = cwd.name.split("-", 1)[1]
    target = cwd / DST_FILE
    if case == CONTROL:
        assert target.read_bytes() == clean
    elif case == "planted":
        assert target.read_bytes() == _planted(clean, DST_WORD)
    elif case == "missing":
        assert not target.exists() and not target.is_symlink()
    elif case == "dangling-link":
        assert target.is_symlink() and not target.exists()
    elif case == "directory":
        assert target.is_dir() and not any(target.iterdir())
    else:
        assert case == "unreadable" and target.stat().st_mode & 0o777 == 0
    return case


def _simulated(strict: bool, clean: bytes) -> Runner:
    def run(command: str, cwd: Path, timeout: float) -> tuple[int | None, str]:
        assert command and timeout > 0
        _assert_staged(cwd, clean)
        target = cwd / DST_FILE
        if not target.is_file() or target.stat().st_mode & 0o444 == 0:
            grep = 2
        else:
            grep = 0 if DST_WORD.encode("utf-8") in target.read_bytes() else 1
        return (0 if grep == 1 else 1) if strict else (0 if grep else 1), ""

    return run


def _scripted(plan: Sequence[int | None], clean: bytes) -> Runner:
    steps = iter(plan)

    def run(command: str, cwd: Path, timeout: float) -> tuple[int | None, str]:
        assert command and timeout > 0
        _assert_staged(cwd, clean)
        return next(steps), f"{cwd}/{DST_FILE}: note"

    return run


def _host_blocks_read(base: Path) -> bool:
    probe = base / "revoke-probe"
    probe.write_bytes(b"x")
    probe.chmod(0)
    blocked = _read_blocked(probe)
    probe.chmod(0o600)
    probe.unlink()
    return blocked


def _dst_real(base: Path) -> None:
    gates = (DST_NEGATED, DST_SAFE, DST_SUBST, DST_GUARDED, "true")
    report = build_report(gates, DST_FILE, DST_WORD, root=base)
    again = build_report(gates, DST_FILE, DST_WORD, root=base)
    assert canon(report) == canon(again) and not list(base.glob("rs-negative-grep-*"))
    rows = [[row["verdict"] for row in gate["cases"]] for gate in report["gates"]]
    unreadable = "false-pass" if _host_blocks_read(base) else "read-not-revoked"
    safe = "rejected" if unreadable == "false-pass" else unreadable
    assert rows[0] == rows[2] == ["rejected", "false-pass", "false-pass", "false-pass", unreadable]
    assert rows[1] == ["rejected", "rejected", "rejected", "rejected", safe]
    assert rows[3] == ["rejected", "rejected", "rejected", "rejected", unreadable]
    assert rows[4] == ["false-pass"] * 4 + [unreadable]
    assert all(gate["control_verdict"] == "pass" for gate in report["gates"])
    assert [gate["references_file"] for gate in report["gates"]] == [True] * 4 + [False]
    assert "<probe>" not in report["gates"][1]["cases"][1]["diagnostic"]
    assert "No such file" in report["gates"][1]["cases"][1]["diagnostic"]
    assert report["false_passes"] == len(report["findings"]) and not report["ok"]
    assert report["tree_files"] == 1 and report["cases_checked"] == 25


def _dst_simulated(base: Path) -> None:
    clean = DEFAULT_CLEAN_TEXT.encode("utf-8")
    for strict, expected in ((False, "false-pass"), (True, "rejected")):
        report = build_report(
            ("sim",), DST_FILE, DST_WORD, runner=_simulated(strict, clean),
            read_blocked=lambda _path: True, root=base,
        )
        rows = report["gates"][0]["cases"]
        assert [row["verdict"] for row in rows] == ["rejected", *[expected] * 4]
        assert report["measured"] and report["ok"] == strict
        assert [item["code"] for item in report["findings"]] == (
            [] if strict else [FINDING_CODES[case] for case in FAULTS[1:]]
        )


def _dst_faults(base: Path) -> None:
    clean = DEFAULT_CLEAN_TEXT.encode("utf-8")
    cases = (
        ((0, 1, 1, 1, 1, 1), ["rejected"] * 5, True),
        ((0, 0, 1, 1, 1, 1), ["false-pass", *["rejected"] * 4], True),
        ((0, 1, 0, 0, 0, 0), ["rejected", *["false-pass"] * 4], True),
        ((1, 1, 1, 1, 1, 1), ["unattributed"] * 5, False),
        ((None, 1, 0, 2, 2, 2), ["unattributed", "false-pass", *["unattributed"] * 3], False),
        ((0, None, 1, 1, 1, 1), ["timeout", *["rejected"] * 4], False),
        ((0, 1, 1, 1, 1), [*["rejected"] * 4, "read-not-revoked"], False),
    )
    for plan, verdicts, measured in cases:
        report = build_report(
            ("scripted",), DST_FILE, DST_WORD, runner=_scripted(plan, clean),
            read_blocked=lambda _path, plan=plan: len(plan) == 6, root=base,
        )
        gate = report["gates"][0]
        assert [row["verdict"] for row in gate["cases"]] == verdicts, plan
        assert report["measured"] == measured and report["ok"] == ("false-pass" not in verdicts)
        assert gate["control_status"] == plan[0]
        assert gate["control_diagnostic"] == f"<probe>/gate0-control/{DST_FILE}: note"
        assert report["false_passes"] == verdicts.count("false-pass") == len(report["findings"])


def _dst_sweep(base: Path, seed: int) -> None:
    rng = random.Random(seed)
    clean = b"x = 1"
    for _ in range(32):
        revoked = rng.random() < 0.75
        plan = [rng.choice((None, 0, 0, 1, 2)) for _ in range(6 if revoked else 5)]
        report = build_report(
            ("sweep",), DST_FILE, DST_WORD, clean_text=clean.decode(),
            runner=_scripted(plan, clean), read_blocked=lambda _path, revoked=revoked: revoked,
            root=base,
        )
        rows = report["gates"][0]["cases"]
        statuses = [row["gate_status"] for row in rows]
        assert statuses == (plan[1:] if revoked else [*plan[1:], None])
        false = [row["case"] for row in rows if row["verdict"] == "false-pass"]
        assert false == [row["case"] for row in rows if row["gate_status"] == 0]
        assert [item["case"] for item in report["findings"]] == false
        assert all(plan[0] == 0 for row in rows if row["verdict"] == "rejected")
        assert report["ok"] == (not false)
        expected = 1 if false else 0 if report["measured"] else 3
        assert _exit_status(report, True) == expected and _exit_status(report, False) == 0


def _dst_tree(base: Path) -> None:
    source = base / "source"
    (source / "src").mkdir(parents=True)
    (source / "src" / "app.py").write_text("print(1)", encoding="utf-8")
    (source / "src" / "lib.py").write_text("x = 2\n", encoding="utf-8")
    (source / "link.py").symlink_to("src/lib.py")
    (source / "linked").symlink_to("src", target_is_directory=True)
    clean = b"print(1)"
    report = build_report(
        ("sim",), DST_FILE, DST_WORD, tree=source, runner=_simulated(True, clean),
        read_blocked=lambda _path: True, root=base,
    )
    assert report["ok"] and report["measured"] and report["rejected"] == 5
    assert report["tree_files"] == 2 and report["skipped_entries"] == 2
    (source / "dirty").mkdir()
    (source / "dirty" / "app.py").write_text(f"x = '{DST_WORD}'\n", encoding="utf-8")
    (source / "plain").write_text("x\n", encoding="utf-8")
    for target in ("dirty/app.py", "plain/app.py", "src"):
        try:
            build_report(("true",), target, DST_WORD, tree=source, root=base)
        except ValueError as exc:
            assert "forbidden" in str(exc) or "directory" in str(exc), exc
        else:
            raise AssertionError(f"tree conflict must fail: {target}")
    try:
        _load_tree(source, limit=2)
    except ValueError as exc:
        assert "exceeds 2 entries" in str(exc)
    else:
        raise AssertionError("the entry bound must hold")


def _dst_usage(base: Path) -> None:
    need = ("--file", DST_FILE, "--forbidden", DST_WORD)
    cases = (
        (),
        ("--gate", "true", "--forbidden", DST_WORD),
        ("--gate", "true", "--file", DST_FILE),
        ("--gate", "true", "--file", "../app.py", "--forbidden", DST_WORD),
        ("--gate", "true", "--file", "/app.py", "--forbidden", DST_WORD),
        ("--gate", "true", "--file", "", "--forbidden", DST_WORD),
        ("--gate", "true", "--file", DST_FILE, "--forbidden", ""),
        ("--gate", "true", "--file", DST_FILE, "--forbidden", "a\nb"),
        ("--gate", " ", *need),
        ("--gate", "x" * (MAX_GATE_CHARS + 1), *need),
        ("--gate", "true", *need, "--clean-text", f"a {DST_WORD}"),
        ("--gate", "true", *need, "--tree", str(base / "missing")),
        ("--gate", "true", *need, "--timeout", "0"),
        ("--gate", "true", *need, "--timeout", "nan"),
        ("--gate", "true", *need, "--timeout", "61"),
        tuple(arg for _ in range(MAX_GATES + 1) for arg in ("--gate", "true")) + need,
    )
    for argv in cases:
        code, output, errors = _capture(lambda argv=argv: main(argv))
        assert code == 2 and output == "" and "error:" in errors, argv


def _dst_cli(base: Path) -> None:
    code, output, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == ""
    assert all(flag in output for flag in ("--gate", "--file", "--forbidden", "--json", "--strict", "--out"))
    negated = ("--gate", DST_NEGATED, "--file", DST_FILE, "--forbidden", DST_WORD)
    code, output, errors = _capture(lambda: main((*negated, "--json")))
    report = json.loads(output)
    assert code == 0 and errors == "" and output == canon(report) + "\n"
    assert not report["ok"] and report["false_passes"] >= 3
    target = base / "nested" / "report.json"
    assert _capture(lambda: main((*negated, "--json", "--strict", "--out", str(target)))) == (1, "", "")
    assert target.read_text(encoding="utf-8") == output
    safe = ("--gate", DST_SAFE, "--file", DST_FILE, "--forbidden", DST_WORD, "--strict")
    code, text, errors = _capture(lambda: main(safe))
    assert errors == "" and code == (0 if _host_blocks_read(base) else EXIT_UNMEASURED)
    assert "case=missing verdict=rejected gate_status=1 diagnostic=grep: src/app.py: No such" in text
    args = build_parser().parse_args(safe)
    clean = DEFAULT_CLEAN_TEXT.encode("utf-8")
    run = _simulated(False, clean)
    code, text, errors = _capture(lambda: _execute(args, run, lambda _path: True, base))
    assert code == EXIT_FALSE_PASS and errors == "" and "case=directory verdict=false-pass" in text
    assert text.endswith("false_passes=4 rejected=1 unmeasured=0 control_failures=0\n")
    args.strict = False
    assert _capture(lambda: _execute(args, run, lambda _path: True, base))[0] == 0
    defaults = build_parser().parse_args(negated)
    assert defaults.gate == [DST_NEGATED] and defaults.tree is None and defaults.clean_text is None
    assert defaults.timeout == DEFAULT_TIMEOUT and defaults.out is None
    assert not defaults.json and not defaults.strict


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary)
        _dst_real(base)
        _dst_simulated(base)
        _dst_faults(base)
        _dst_sweep(base, 20261207)
        _dst_tree(base)
        _dst_usage(base)
        _dst_cli(base)


if __name__ == "__main__":
    raise SystemExit(main())
