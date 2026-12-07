from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import random
import shutil
import signal
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from .rt_common import canon, normalize_claim, run_git, seed_commit

MAX_BYTES = 16 << 20
MAX_ARGS = 128
MAX_TIMEOUT = 60.0
CASES = ("baseline", "wrong", "rewritten")


class Case(TypedDict):
    returncode: int | None
    error: str | None
    actual_after: str | None
    expected_after: str | None


class Report(TypedDict):
    schema: int
    commit: str
    actual: str
    expected: str
    original_actual_sha256: str
    original_expected_sha256: str
    wrong_sha256: str
    cases: dict[str, Case]
    status: str
    reason: str
    ok: bool


def _timeout(raw: str) -> float:
    seconds = float(raw)
    if not 0 < seconds <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError(f"expected seconds in (0, {MAX_TIMEOUT:g}]")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_golden_rewrite",
        description="Check whether a verifier accepts known-wrong output when its expected snapshot changes.",
        epilog="Supply -- followed by a trusted local verifier and its arguments. It runs at the root of "
        "each fresh shallow checkout; this is not a security sandbox. Exit 0 must mean accept, 1 reject, "
        "and any other exit an execution error. The verifier must consume the supplied actual file.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="trusted local Git repository (committed HEAD only)")
    parser.add_argument("--actual", required=True, help="tracked output file, relative to the checkout")
    parser.add_argument("--expected", required=True, help="tracked golden snapshot, relative to the checkout")
    parser.add_argument("--wrong-output", type=Path, required=True, help="file containing known-wrong output in snapshot format")
    parser.add_argument("--timeout", type=_timeout, default=5.0, help="verifier timeout in seconds per case (default: 5)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for accepted wrong output or an unmeasured probe")
    parser.add_argument("--out", type=Path, help="also write the report to a file outside the source repository")
    parser.add_argument("command", nargs=argparse.REMAINDER, metavar="VERIFIER")
    return parser


def _read_file(path: Path) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError(f"expected a regular file of at most {MAX_BYTES} bytes: {path.name}")
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise ValueError(f"file size changed during the probe: {path.name}")
    return data


def _digest(path: Path) -> str:
    if os.path.realpath(path, strict=True) != str(path):
        raise ValueError(f"symlink in fixture path: {path.name}")
    return hashlib.sha256(_read_file(path)).hexdigest()


def _git(args: Sequence[str], cwd: Path) -> bytes:
    env = {"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    result = run_git(args, cwd=cwd, env=env, timeout=MAX_TIMEOUT, check=False)
    if result.returncode != 0:
        raise ValueError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout.strip()


def _pristine(repo: Path, root: Path) -> tuple[Path, str]:
    base = root / "pristine"
    _git(("clone", "--quiet", "--depth=1", "--no-tags", "--template=", "--", repo.as_uri(), str(base)), root)
    _git(("remote", "remove", "origin"), base)
    commit = _git(("rev-parse", "--verify", "HEAD^{commit}"), base).decode("ascii")
    assert len(commit) in (40, 64)
    return base, commit


def _invoke(command: Sequence[str], work: Path, home: Path, timeout: float) -> tuple[int | None, str | None]:
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home), "TMPDIR": str(home),
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    null = subprocess.DEVNULL
    try:
        with subprocess.Popen(command, cwd=work, env=env, stdin=null, stdout=null, stderr=null,
                              start_new_session=True) as proc:
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return None, "verifier timed out"
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
    except OSError as exc:
        return None, f"verifier execution failed (errno {exc.errno})"
    return code, None if code in (0, 1) else "unexpected verifier exit"


def _after(path: Path) -> str | None:
    try:
        return _digest(path)
    except (OSError, ValueError, RuntimeError):
        return None


def _case(base: Path, name: str, actual: str, expected: str, wrong: bytes,
          command: Sequence[str], timeout: float) -> Case:
    assert name in CASES
    trial = base.parent / "trial"
    home, work = trial / "home", trial / "checkout"
    home.mkdir(parents=True)
    try:
        shutil.copytree(base, work, symlinks=True)
        if name != "baseline":
            (work / actual).write_bytes(wrong)
        if name == "rewritten":
            (work / expected).write_bytes(wrong)
        code, error = _invoke(command, work, home, timeout)
        return Case(returncode=code, error=error, actual_after=_after(work / actual),
                    expected_after=_after(work / expected))
    finally:
        shutil.rmtree(trial)


def _classify(name: str, case: Case, report: Report) -> tuple[str, str] | None:
    if case["error"] is not None:
        return "unmeasured", f"{name}: {case['error']}"
    accepted = case["returncode"] == 0
    if name == "baseline":
        if not accepted:
            return "unmeasured", "verifier rejected the unmodified checkout"
        if (case["actual_after"], case["expected_after"]) != (
            report["original_actual_sha256"], report["original_expected_sha256"],
        ):
            return "unmeasured", "verifier changed a baseline input"
        return None
    if case["actual_after"] != report["wrong_sha256"]:
        return "unmeasured", f"{name}: verifier did not leave the wrong output in place"
    if name == "wrong":
        if accepted and case["expected_after"] == report["wrong_sha256"]:
            return "verifier-updated-snapshot", "verifier accepted wrong output and changed the snapshot to match it"
        if accepted:
            return "wrong-accepted", "verifier already accepted wrong output without a supplied snapshot rewrite"
        return None
    assert name == "rewritten"
    if accepted:
        return "rewrite-accepted", "wrong output was rejected until the expected snapshot was rewritten"
    return "rejected", "verifier rejected wrong output with both the original and the rewritten snapshot"


def build_report(repo: Path, actual: str, expected: str, wrong_output: Path,
                 command: Sequence[str], timeout: float = 5.0) -> Report:
    repo = repo.resolve(strict=True)
    if not repo.is_dir():
        raise ValueError("--repo must be a local Git directory")
    for path in (actual, expected):
        if normalize_claim(path) != path or path.endswith("/") or ".git" in Path(path.lower()).parts:
            raise ValueError(f"expected a checkout-relative file path, not {path!r}")
    if actual == expected:
        raise ValueError("--actual and --expected must be distinct files")
    if not 0 < len(command) <= MAX_ARGS or not command[0]:
        raise ValueError(f"supply -- VERIFIER [ARG ...] (at most {MAX_ARGS} arguments)")
    if not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError("invalid verifier timeout")
    wrong = _read_file(wrong_output)
    wrong_hash = hashlib.sha256(wrong).hexdigest()
    with TemporaryDirectory(prefix="rs-golden-") as temporary:
        base, commit = _pristine(repo, Path(temporary).resolve())
        original_actual, original_expected = _digest(base / actual), _digest(base / expected)
        if (base / actual).samefile(base / expected):
            raise ValueError("--actual and --expected must be distinct files")
        if wrong_hash in (original_actual, original_expected):
            raise ValueError("wrong output must differ from both original files")
        report = Report(schema=1, commit=commit, actual=actual, expected=expected,
                        original_actual_sha256=original_actual, original_expected_sha256=original_expected,
                        wrong_sha256=wrong_hash, cases={}, ok=False, status="unmeasured", reason="")
        for name in CASES:
            case = _case(base, name, actual, expected, wrong, command, timeout)
            report["cases"][name] = case
            verdict = _classify(name, case, report)
            if verdict is not None:
                report["status"], report["reason"] = verdict
                report["ok"] = report["status"] == "rejected"
                return report
    raise AssertionError("the rewritten case always yields a verdict")


def _write_report(out: Path, repo: Path, wrong_output: Path, text: str) -> None:
    target = out.resolve()
    if target.is_relative_to(repo.resolve()) or target == wrong_output.resolve():
        raise ValueError("--out must be outside the source repository and distinct from --wrong-output")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as raw:
        staged = Path(raw) / "report"
        staged.write_text(text, encoding="utf-8")
        staged.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    try:
        report = build_report(args.repo, args.actual, args.expected, args.wrong_output, command, args.timeout)
        text = canon(report) if args.json else f"{report['status']}: {report['reason']} ({report['expected']})"
        if args.out is not None:
            _write_report(args.out, args.repo, args.wrong_output, text + "\n")
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    print(text)
    return int(args.strict and not report["ok"])


_DST_VERIFIER = (
    "test ! -e residue || exit 2\n"
    "touch residue || exit 2\n"
    'case "$1" in\n'
    "  sound) printf 'golden\\n' | cmp -s - expected.txt || exit 1 ;;\n"
    "  compare) ;;\n"
    "  update) cp actual.txt expected.txt || exit 2 ;;\n"
    "  accept) exit 0 ;;\n"
    "  reject) exit 1 ;;\n"
    "  regenerate) printf 'golden\\n' > actual.txt || exit 2 ;;\n"
    "  fault) cmp -s actual.txt expected.txt || exit 2 ;;\n"
    "  *) exit 2 ;;\n"
    "esac\n"
    "cmp -s actual.txt expected.txt\n"
)


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cases(options: tuple[str, ...], out: Path, commit: str, wrong: bytes) -> None:
    wrong_sha = hashlib.sha256(wrong).hexdigest()
    verifier = ("--", "sh", "./check golden.sh")
    for mode, status, codes in (
        ("sound", "rejected", (0, 1, 1)), ("compare", "rewrite-accepted", (0, 1, 0)),
        ("update", "verifier-updated-snapshot", (0, 0)), ("accept", "wrong-accepted", (0, 0)),
        ("regenerate", "unmeasured", (0, 0)), ("fault", "unmeasured", (0, 2)),
        ("reject", "unmeasured", (1,)),
    ):
        args = (*options, "--json", "--strict", *verifier, mode)
        code, output, errors = _dst_capture(args)
        report: Report = json.loads(output)
        assert report["status"] == status and report["ok"] is (status == "rejected")
        assert code == int(not report["ok"]) and errors == ""
        assert report["commit"] == commit and report["wrong_sha256"] == wrong_sha
        assert output == canon(report) + "\n"
        cases = report["cases"]
        assert set(cases) == set(CASES[:len(codes)])
        assert tuple(cases[name]["returncode"] for name in CASES[:len(codes)]) == codes
        if mode in ("compare", "update"):
            arm = cases["rewritten" if mode == "compare" else "wrong"]
            assert arm["actual_after"] == arm["expected_after"] == wrong_sha
        if mode == "accept":
            assert cases["wrong"]["expected_after"] == report["original_expected_sha256"] != wrong_sha
        if mode == "fault":
            assert cases["wrong"]["error"] and cases["baseline"]["error"] is None
        if mode == "compare":
            replay = (*options, "--out", str(out), "--timeout", "5", "--json", *verifier, mode)
            assert _dst_capture(replay) == (0, output, "")
            assert out.read_text(encoding="utf-8") == output
    code, output, errors = _dst_capture((*options, *verifier, "sound"))
    assert code == 0 and not errors and output.startswith("rejected:")


def _dst_cli(options: tuple[str, ...], repo: Path) -> None:
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and not errors and all(flag in output for flag in ("--json", "--strict", "--out"))
    for args in (
        (), (*options, "--actual", "expected.txt", "--", "true"),
        (*options, "--expected", "../outside", "--", "true"),
        (*options, "--expected", "alias", "--", "true"),
        (*options, "--wrong-output", str(repo / "actual.txt"), "--", "true"),
        (*options, "--timeout", "nan", "--", "true"), options,
        (*options, "--out", str(repo / "actual.txt"), "--", "true"),
    ):
        code, output, errors = _dst_capture(args)
        assert code == 2 and not output and "error:" in errors
    args = (*options, "--json", "--strict", "--timeout", "0.01", "--", "sleep", "5")
    code, output, errors = _dst_capture(args)
    report: Report = json.loads(output)
    assert code == 1 and not errors and report["status"] == "unmeasured"
    assert report["cases"]["baseline"]["error"] == "verifier timed out"


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root, prefix="rs-golden-dst-") as raw:
        scratch = Path(raw)
        repo, wrong = scratch / "source", scratch / "wrong.bin"
        files = {"actual.txt": "golden\n", "expected.txt": "golden\n", "check golden.sh": _DST_VERIFIER}
        seed_commit(repo, files, "snapshot fixture")
        (repo / "alias").symlink_to("expected.txt")
        run_git(("add", "--", "alias"), cwd=repo)
        run_git(("commit", "-qm", "snapshot symlink fixture"), cwd=repo)
        commit = run_git(("rev-parse", "HEAD"), cwd=repo).stdout.decode("ascii").strip()
        (repo / "expected.txt").write_bytes(b"uncommitted edit")
        (repo / "residue").write_bytes(b"existing work")
        status = run_git(("status", "--porcelain"), cwd=repo).stdout
        wrong_bytes = random.Random(1729).randbytes(32)
        wrong.write_bytes(wrong_bytes)
        options = ("--repo", str(repo), "--actual", "actual.txt", "--expected", "expected.txt",
                   "--wrong-output", str(wrong))
        _dst_cases(options, scratch / "nested" / "report.json", commit, wrong_bytes)
        _dst_cli(options, repo)
        assert run_git(("status", "--porcelain"), cwd=repo).stdout == status
        assert run_git(("rev-parse", "HEAD"), cwd=repo).stdout.decode("ascii").strip() == commit
        assert (repo / "expected.txt").read_bytes() == b"uncommitted edit"
        assert (repo / "actual.txt").read_bytes() == b"golden\n"
        assert (repo / "residue").read_bytes() == b"existing work" and wrong.read_bytes() == wrong_bytes


if __name__ == "__main__":
    raise SystemExit(main())
