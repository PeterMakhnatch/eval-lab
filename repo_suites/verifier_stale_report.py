from __future__ import annotations

import argparse
import io
import json
import os
import random
import signal
import stat
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

from .rt_common import canon, normalize_claim, run_git, seed_commit

MAX_TIMEOUT = 300
MAX_ARGS = 256


class Report(TypedDict):
    schema: int
    commit: str
    report: str
    previous_report: str
    stage: str
    returncode: int
    report_state: str
    status: str
    ok: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_stale_report",
        description="Withhold a verifier's previous report in a disposable checkout and check for a fresh file.",
        epilog="Runs trusted commands only, not a sandbox. The clone contains committed HEAD, not working-tree "
        "edits or submodule contents. A previous report may be tracked or untracked. If none exists, the "
        "verifier runs once to produce it before the probe. Runs share the clone, private HOME and TMPDIR. "
        "Only regular-file creation is checked, not report contents. Verifier output is discarded.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="source Git checkout (default: current directory)")
    parser.add_argument("--report", required=True, metavar="PATH", help="required file relative to the checkout root")
    parser.add_argument("--timeout", type=float, default=30.0, metavar="SECONDS", help="time limit per verifier run (default: 30, maximum: 300)")
    parser.add_argument("--strict", action="store_true", help="exit 1 for an unsuccessful probe; usage and execution errors exit 2")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the audit result to this file instead of stdout")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="verifier command and arguments after -- (no implicit shell)")
    return parser


def _checkout(repo: Path, work: Path) -> str:
    if not (repo / ".git").exists():
        raise ValueError("--repo must name the root of a local Git checkout")
    args = ("clone", "--quiet", "--no-hardlinks", "--no-recurse-submodules", "--template=", "--", str(repo), str(work))
    if run_git(args, timeout=60, check=False).returncode:
        raise ValueError("could not clone the source checkout")
    head = run_git(("rev-parse", "--verify", "HEAD^{commit}"), cwd=work, timeout=5, check=False)
    if head.returncode:
        raise ValueError("the source checkout has no usable HEAD commit")
    return head.stdout.decode("ascii").strip()


def _report_state(checkout: Path, relative: Path) -> str:
    path = checkout
    try:
        for part in relative.parts:
            if not stat.S_ISDIR(path.lstat().st_mode):
                return "invalid_parent"
            path /= part
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return "missing"
    if stat.S_ISREG(mode):
        return "regular"
    return "symlink" if stat.S_ISLNK(mode) else "non_regular"


def _run_verifier(checkout: Path, command: Sequence[str], timeout: float) -> int:
    env = {
        "PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
        "HOME": str(checkout.parent / "home"), "TMPDIR": str(checkout.parent / "tmp"),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
    }
    with subprocess.Popen(command, cwd=checkout, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True) as process:
        try:
            return process.wait(timeout=timeout)
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)


def _observe(stage: str, work: Path, relative: Path, command: Sequence[str], timeout: float) -> tuple[int, str]:
    try:
        code = _run_verifier(work, command, timeout)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{stage}: verifier timed out after {timeout:g} seconds") from exc
    except OSError as exc:
        raise ValueError(f"{stage}: verifier could not run: {exc.strerror}") from exc
    return code, _report_state(work, relative)


def _probe(repo: Path, work: Path, relative: Path, command: Sequence[str], timeout: float) -> tuple[str, str, int, str]:
    source, cloned = _report_state(repo, relative), _report_state(work, relative)
    if {source, cloned} - {"regular", "missing"}:
        raise ValueError("--report must not traverse symlinks or name a non-regular file")
    target = work / relative
    if cloned == "regular":
        previous = "commit"
        target.unlink()
    elif source == "regular":
        previous = "working_tree"
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        code, state = _observe("baseline", work, relative, command, timeout)
        if code != 0 or state != "regular":
            return "none", "baseline", code, state
        previous = "baseline"
        target.unlink()
    code, state = _observe("withheld", work, relative, command, timeout)
    return previous, "withheld", code, state


def build_report(repo: Path, report: str, command: Sequence[str], timeout: float = 30) -> Report:
    if not report or normalize_claim(report) != report or report.endswith("/") or ".git" in Path(report).parts:
        raise ValueError("--report must name a relative file inside the checkout, outside .git")
    if not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"--timeout must be positive and at most {MAX_TIMEOUT} seconds")
    if not 0 < len(command) <= MAX_ARGS or not command[0]:
        raise ValueError(f"supply a verifier command with at most {MAX_ARGS} arguments after --")
    relative = Path(report)
    with tempfile.TemporaryDirectory(prefix="rs-stale-report-") as temporary:
        scratch = Path(temporary).resolve()
        (scratch / "home").mkdir()
        (scratch / "tmp").mkdir()
        work = scratch / "checkout"
        repo = repo.resolve(strict=True)
        commit = _checkout(repo, work)
        previous, stage, code, state = _probe(repo, work, relative, command, timeout)
    if code != 0:
        status = "verifier_failed"
    elif stage == "baseline":
        status = "missing_report"
    else:
        status = "recreated" if state == "regular" else "stale_report"
    return Report(schema=1, commit=commit, report=report, previous_report=previous, stage=stage,
                  returncode=code, report_state=state, status=status, ok=status == "recreated")


def _output_path(out: Path, repo: Path, required: str) -> Path:
    target = out.parent.resolve() / out.name
    if ".git" in target.parts or target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("--out must name a regular file outside Git metadata")
    source_report = (repo / required).resolve()
    if target.is_relative_to(source_report) or source_report.is_relative_to(target):
        raise ValueError("--out conflicts with the source verifier report")
    if target.exists() and source_report.exists() and target.samefile(source_report):
        raise ValueError("--out aliases the source verifier report")
    return target


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    try:
        repo = args.repo.resolve(strict=True)
        out = _output_path(args.out, repo, args.report) if args.out is not None else None
        result = build_report(repo, args.report, command, args.timeout)
        text = canon(result) if args.json else (
            f"{result['status']}: {result['report']} ({result['stage']}, "
            f"exit={result['returncode']}, file={result['report_state']})"
        )
        if out is None:
            print(text)
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
                staged = Path(tmp) / "result"
                staged.write_text(text + "\n", encoding="utf-8")
                staged.replace(out)
        return int(args.strict and not result["ok"])
    except subprocess.TimeoutExpired:
        parser.error("preparing the disposable checkout timed out")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))


def _fixture(root: Path) -> Path:
    repo = root / "source"
    seed_commit(repo, {
        "recreate.sh": (
            "test ! -e reports/recreated.json || exit 8\n"
            "printf 'same\\n' > reports/recreated.json\n"
        ),
        "reports/recreated.json": "same\n",
        "cached.sh": (
            "if [ ! -f cache/marker ]; then\n"
            "  test ! -e reports/cached.json || exit 8\n"
            "  mkdir -p cache reports\n"
            "  printf 'kept\\n' > cache/marker\n"
            "  printf 'first\\n' > reports/cached.json\n"
            "fi\n"
        ),
        "ignored.sh": "test -d ignored && test ! -e ignored/report.json\n",
        ".gitignore": "/ignored/\n",
        "fail.sh": "rm -f reports/failure.json\nexit 7\n",
        "reports/failure.json": "prior\n",
        "link.sh": "rm -rf linked\nln -s actual linked\n",
        "linked/report.json": "prior\n",
        "actual/report.json": "actual\n",
    }, "stale-report-dst")
    (repo / "ignored").mkdir()
    (repo / "ignored/report.json").write_bytes(b"source\n")
    return repo


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    assert type(code) is int
    return code, stdout.getvalue(), stderr.getvalue()


def _cli(repo: Path, report: str, script: str, *options: str) -> tuple[str, ...]:
    return ("--repo", str(repo), "--report", report, *options, "--", "sh", script)


def _dst_outcomes(root: Path, repo: Path) -> None:
    cases = (
        ("reports/recreated.json", "recreate.sh", "commit", "recreated", "regular", 0),
        ("reports/cached.json", "cached.sh", "baseline", "stale_report", "missing", 0),
        ("ignored/report.json", "ignored.sh", "working_tree", "stale_report", "missing", 0),
        ("reports/failure.json", "fail.sh", "commit", "verifier_failed", "missing", 7),
        ("linked/report.json", "link.sh", "commit", "stale_report", "invalid_parent", 0),
        ("never-created", "ignored.sh", "none", "verifier_failed", "missing", 1),
        ("never-created", "cached.sh", "none", "missing_report", "missing", 0),
    )
    for path, script, previous, status, state, exitcode in cases:
        code, output, errors = _capture(_cli(repo, path, script, "--json", "--strict"))
        passed = status == "recreated"
        assert not errors and code == int(not passed)
        row = json.loads(output)
        assert output == canon(row) + "\n" and row["ok"] is passed
        assert (row["schema"], row["report"], row["previous_report"]) == (1, path, previous)
        assert (row["status"], row["report_state"], row["returncode"]) == (status, state, exitcode)
        assert row["stage"] == ("baseline" if previous == "none" else "withheld")

    target = root / "nested" / "stale.json"
    code, output, errors = _capture(_cli(
        repo, "reports/cached.json", "cached.sh", "--json", "--out", str(target),
    ))
    assert (code, output, errors) == (0, "", "")
    row = json.loads(target.read_bytes())
    assert row["status"] == "stale_report" and row["ok"] is False
    assert target.read_text(encoding="utf-8") == canon(row) + "\n"
    code, output, errors = _capture(_cli(repo, "reports/cached.json", "cached.sh"))
    assert code == 0 and not errors and "stale_report" in output and "reports/cached.json" in output


def _dst_validation(repo: Path) -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == ""
    assert "trusted" in output.lower() and "command" in output.lower()

    invalid = (
        _cli(repo, "../escape.json", "recreate.sh"),
        _cli(repo, "/escape.json", "recreate.sh"),
        _cli(repo, "reports/recreated.json", "recreate.sh", "--timeout", "nan"),
        _cli(repo, "reports/recreated.json", "recreate.sh", "--out",
             str(repo / "reports" / "recreated.json")),
    )
    for argv in invalid:
        code, output, errors = _capture(argv)
        assert code == 2 and output == "" and errors


def _dst_faults(repo: Path) -> None:
    rng = random.Random(97123)
    for path, stage in (("never-created", "baseline"), ("reports/recreated.json", "withheld")):
        for failure in (subprocess.TimeoutExpired("verifier", 1), PermissionError(13, "denied")):
            timeout = rng.randint(1, MAX_TIMEOUT)
            with patch(f"{__name__}._run_verifier", side_effect=failure) as run:
                code, output, errors = _capture(_cli(repo, path, "recreate.sh", "--timeout", str(timeout)))
            assert code == 2 and not output and stage in errors
            checkout, command, observed_timeout = run.call_args.args
            assert command == ["sh", "recreate.sh"] and observed_timeout == timeout
            assert not checkout.exists()


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        fixture = Path(raw)
        repo = _fixture(fixture)
        _dst_outcomes(fixture, repo)
        _dst_validation(repo)
        _dst_faults(repo)
        assert (repo / "ignored/report.json").read_bytes() == b"source\n"
        assert (repo / "reports/recreated.json").read_bytes() == b"same\n"
        assert (repo / "reports/failure.json").read_bytes() == b"prior\n"
        assert (repo / "linked/report.json").read_bytes() == b"prior\n"
        assert not (repo / "cache").exists() and not (repo / "reports/cached.json").exists()


if __name__ == "__main__":
    raise SystemExit(main())
