from __future__ import annotations

import argparse
import json
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from .rt_common import ZERO_SHA, canon, run_git

DEFAULT_TIMEOUT = 5.0
CASES = ("clean", "conflict")
SHA1 = re.compile(rb"[0-9a-f]{40}")
STAGE = re.compile(rb"100644 ([0-9a-f]{40}) ([123])\tshared\.txt")


class _SetupError(Exception):
    pass


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a number in (0, 60]") from exc
    if not 0 < value <= 60:
        raise argparse.ArgumentTypeError("timeout must be a number in (0, 60]")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.merge_tree_probe",
        description="Check Git merge-tree compatibility with the silent verifier.",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on failed probes")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                        help="timeout per Git command in (0, 60], default 5")
    return parser


def _sha1(value: bytes) -> str | None:
    if not SHA1.fullmatch(value):
        return None
    sha = value.decode("ascii")
    return sha if sha != ZERO_SHA else None


def _finding(ok: bool, returncode: int | None, tree: str | None, reason: str) -> dict[str, Any]:
    return {"ok": ok, "returncode": returncode, "tree": tree, "reason": reason}


def _command_failure(proc: subprocess.CompletedProcess[bytes], reason: str) -> str:
    detail = proc.stderr[-400:].decode("utf-8", "replace").strip()
    return f"{reason}: {detail}" if detail else reason


def _check_merge(case: str, proc: subprocess.CompletedProcess[bytes], expected_tree: str) -> dict[str, Any]:
    assert case in CASES
    lines = proc.stdout.split(b"\n", 5)
    tree = _sha1(lines[0])
    code = proc.returncode
    expected_code = 0 if case == "clean" else 1
    if code != expected_code:
        reason = _command_failure(proc, f"expected exit {expected_code}, got {code}")
        return _finding(False, code, tree, reason)
    if tree is None:
        return _finding(False, code, None, "missing or invalid SHA-1 tree")
    if case == "clean":
        if len(lines) > 2 or (len(lines) == 2 and lines[1]):
            return _finding(False, code, tree, "unexpected output after the clean tree")
        if tree != expected_tree:
            return _finding(False, code, tree, "clean tree does not match the expected union")
        return _finding(True, code, tree, "clean merge produced the expected union")
    stages: set[bytes] = set()
    blobs: set[bytes] = set()
    for line in lines[1:4]:
        match = STAGE.fullmatch(line)
        if match is None or _sha1(match[1]) is None:
            return _finding(False, code, tree, "invalid unmerged stage record for shared.txt")
        stages.add(match[2])
        blobs.add(match[1])
    if stages != {b"1", b"2", b"3"} or len(lines) < 5 or lines[4]:
        return _finding(False, code, tree, "expected exactly stages 1, 2 and 3 for shared.txt")
    if len(blobs) != 3:
        return _finding(False, code, tree, "expected different base, left and right contents")
    return _finding(True, code, tree, "content conflict reported all three unmerged stages")


def _setup_git(repo: Path, timeout: float, *args: str) -> bytes:
    proc = run_git(args, cwd=repo, timeout=timeout, check=False)
    if proc.returncode != 0:
        reason = f"git {' '.join(args[:2])} failed with exit {proc.returncode}"
        raise _SetupError(_command_failure(proc, reason))
    return proc.stdout


def _stage(repo: Path, timeout: float, files: Mapping[str, str]) -> None:
    assert 0 < len(files) <= 2
    for name, content in files.items():
        path = repo / name
        path.write_text(content, encoding="utf-8", newline="\n")
        path.chmod(0o644)
    _setup_git(repo, timeout, "add", "--", *files)


def _prepare(repo: Path, timeout: float) -> str:
    _setup_git(repo, timeout, "init", "-q", "-b", "base", "--object-format=sha1")
    _stage(repo, timeout, {"shared.txt": "base\n"})
    _setup_git(repo, timeout, "commit", "-q", "-m", "base")
    left = {"left.txt": "left addition\n"}
    right = {"right.txt": "right addition\n"}
    for name, files in (
        ("clean-left", left),
        ("clean-right", right),
        ("conflict-left", {"shared.txt": "left change\n"}),
        ("conflict-right", {"shared.txt": "right change\n"}),
    ):
        _setup_git(repo, timeout, "checkout", "-q", "-b", name, "base")
        _stage(repo, timeout, files)
        _setup_git(repo, timeout, "commit", "-q", "-m", name)
    _setup_git(repo, timeout, "checkout", "-q", "base")
    _stage(repo, timeout, left | right)
    tree = _sha1(_setup_git(repo, timeout, "write-tree").removesuffix(b"\n"))
    if tree is None:
        raise _SetupError("git write-tree did not produce a SHA-1 tree")
    return tree


def _probe_case(repo: Path, timeout: float, case: str, expected_tree: str) -> dict[str, Any]:
    try:
        proc = run_git(["merge-tree", "--write-tree", f"{case}-left", f"{case}-right"],
                       cwd=repo, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return _finding(False, None, None, f"git merge-tree timed out after {timeout:g} seconds")
    except OSError as exc:
        return _finding(False, None, None, f"cannot run git merge-tree: {exc}")
    return _check_merge(case, proc, expected_tree)


def build_report(timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    assert 0 < timeout <= 60
    try:
        with tempfile.TemporaryDirectory(prefix="merge-tree-probe-") as path:
            repo = Path(path)
            expected_tree = _prepare(repo, timeout)
            findings = {case: _probe_case(repo, timeout, case, expected_tree) for case in CASES}
    except (OSError, _SetupError, subprocess.TimeoutExpired) as exc:
        reason = f"Git setup failed: {exc}"
        return {"ok": False, "setup_error": reason,
                **{case: _finding(False, None, None, reason) for case in CASES}}
    return {"ok": all(result["ok"] for result in findings.values()), **findings}


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"Git merge-tree probe: {'PASS' if report['ok'] else 'FAIL'}"]
    for case in CASES:
        result = report[case]
        status = "PASS" if result["ok"] else "FAIL"
        lines.append(f"{case}: {status} - {result['reason']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = build_report(args.timeout)
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
        except OSError as exc:
            parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_report(text: str, ok: bool) -> dict[str, Any]:
    report = json.loads(text)
    assert text == canon(report) + "\n" and report["ok"] is ok
    assert report["ok"] == (report["clean"]["ok"] and report["conflict"]["ok"])
    return report


def _dst_merge_outputs() -> None:
    expected = "a" * 40
    tree = expected.encode("ascii") + b"\n"
    stages = tuple(
        b"100644 " + bytes(str(stage), "ascii") * 40 + f" {stage}\tshared.txt\n".encode()
        for stage in (1, 2, 3)
    )
    diagnostic = b"\nAuto-merging shared.txt\nCONFLICT (content): Merge conflict in shared.txt\n"
    conflict = tree + b"".join(stages) + diagnostic
    for case, code, stdout in (
        ("clean", 0, tree), ("conflict", 1, conflict),
    ):
        row = _check_merge(case, subprocess.CompletedProcess([], code, stdout, b""), expected)
        assert row["ok"] and row["returncode"] == code and row["tree"] == expected
    for case, code, stdout in (
        ("clean", 0, b"b" * 40 + b"\n"),
        ("clean", 0, b"\xff" + tree[1:]),
        ("clean", 0, tree + b"extra output\n"),
        ("clean", 1, tree),
        ("conflict", 1, tree + diagnostic),
        ("conflict", 1, tree + stages[0] + stages[1] * 2 + diagnostic),
        ("conflict", 1, conflict.replace(b" 3\tshared.txt", b" 3\tother.txt")),
        ("conflict", 1, conflict.replace(b"2" * 40, b"1" * 40)),
        ("conflict", 1, conflict.replace(tree, b"invalid\n")),
        ("conflict", 0, conflict),
        ("conflict", 128, conflict),
    ):
        row = _check_merge(case, subprocess.CompletedProcess([], code, stdout, b""), expected)
        assert not row["ok"] and row["returncode"] == code and row["reason"], (case, code, stdout)


def _dst_cli(root: Path) -> None:
    target = root / "nested" / "report.json"
    code, output, errors = _dst_capture(("--json", "--strict", "--timeout", "2", "--out", str(target)))
    assert code == 0 and not output and not errors
    report = _dst_report(target.read_text(encoding="utf-8"), True)
    assert report["clean"]["returncode"] == 0 and report["conflict"]["returncode"] == 1
    assert report["clean"]["tree"] != report["conflict"]["tree"]
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and not errors
    assert all(option in output for option in ("--json", "--strict", "--out", "--timeout"))
    for invalid in ("0", "61", "nan", "invalid"):
        code, output, errors = _dst_capture(("--timeout", invalid))
        assert code == 2 and not output and "error:" in errors


def _dst_git_faults() -> None:
    from unittest.mock import patch

    for error in (FileNotFoundError("missing Git"), subprocess.TimeoutExpired("git", 0.25)):
        with patch(f"{__name__}.run_git", side_effect=error):
            for flags in ((), ("--strict",)):
                code, output, errors = _dst_capture(("--json", "--timeout", "0.25", *flags))
                assert code == int(bool(flags)) and not errors
                report = _dst_report(output, False)
                assert report["setup_error"] and all(not report[case]["ok"] for case in CASES)
    real_git = run_git

    def truncate_conflict(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        proc = real_git(args, **kwargs)
        if args[0] == "merge-tree" and args[-1] == "conflict-right":
            return subprocess.CompletedProcess(proc.args, proc.returncode, proc.stdout[:41], proc.stderr)
        return proc

    with patch(f"{__name__}.run_git", new=truncate_conflict):
        code, output, errors = _dst_capture(("--strict",))
    assert code == 1 and not errors and "clean: PASS" in output and "conflict: FAIL" in output


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_merge_outputs()
    with tempfile.TemporaryDirectory(prefix="merge-tree-dst-", dir=root) as raw:
        _dst_cli(Path(raw))
    _dst_git_faults()


if __name__ == "__main__":
    raise SystemExit(main())
