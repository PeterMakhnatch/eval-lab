from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from .rt_common import canon

BASH = {"bash": "/bin/bash", "/bin/bash": "/bin/bash", "/usr/bin/bash": "/usr/bin/bash"}
LONG_FLAGS = ("--noprofile", "--norc", "--posix")
FORMS = ("script", "command")
MAX_WORDS = 16
STARTUP = "RS_BASH_STARTUP_MARKER=present\n"
FIRST_CHECK = '''printf 'first-check:%s\\n' "${RS_BASH_STARTUP_MARKER-absent}"\n'''


class Report(TypedDict):
    schema: int
    launcher: list[str]
    form: str
    sourced_before_first_check: bool
    ok: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.verifier_bash_startup",
        description="Check whether a noninteractive Bash launch sources an inherited BASH_ENV before its first check.",
        epilog="Supply a launcher prefix, not the verifier body. The disposable local seat uses only a fixed "
        "marker file, never your BASH_ENV or verifier. Example: --strict --launcher env -u BASH_ENV bash -eu. "
        "Exit: 0 advisory or clean, 1 strict finding, 2 invalid launch or inconclusive probe.",
        allow_abbrev=False,
    )
    parser.add_argument("--form", choices=FORMS, default="script", help="probe a script file or a bash -c command")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if the startup marker reaches the first check")
    parser.add_argument("--out", type=Path, help="write the report here instead of stdout")
    parser.add_argument(
        "--launcher", nargs=argparse.REMAINDER, default=("bash",), metavar="WORD",
        help="last option: [env [-i | -u BASH_ENV]] bash [flags]. Supports -e, -u, -p, -o pipefail, "
        "--noprofile, --norc and --posix; defaults to bash",
    )
    return parser


def _prefix(words: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    if not 1 <= len(words) <= MAX_WORDS or any(len(word) > 32 for word in words):
        raise ValueError(f"expected 1 to {MAX_WORDS} short launcher words")
    args = tuple(words)
    pos = 0
    prefix: tuple[str, ...] = ()
    if args[0] in ("env", "/usr/bin/env"):
        pos = 1
        if args[1:2] == ("-i",):
            pos = 2
        elif args[1:3] == ("-u", "BASH_ENV"):
            pos = 3
        prefix = ("/usr/bin/env", *args[1:pos])
    if pos == len(args) or args[pos] not in BASH:
        raise ValueError("expected a system bash, optionally preceded by env, env -i, or env -u BASH_ENV")
    bash = BASH[args[pos]]
    options = args[pos + 1:]
    i = 0
    while i < len(options):
        word = options[i]
        if options[i:i + 2] == ("-o", "pipefail"):
            i += 2
            continue
        short = 2 <= len(word) <= 4 and word.startswith("-") and all(c in "eup" for c in word[1:])
        if not short and word not in LONG_FLAGS:
            raise ValueError("unsupported launcher flag or body; select script or command with --form")
        i += 1
    return bash, (*prefix, bash, *options)


def _observe(argv: tuple[str, ...], seat: Path, inherit: bool, stage: str) -> bool:
    env = {"HOME": str(seat), "PATH": os.defpath, "LC_ALL": "C"}
    if inherit:
        env["BASH_ENV"] = "./startup.env"
    try:
        done = subprocess.run(
            argv, cwd=seat, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=1, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{stage}: Bash launch timed out") from exc
    except OSError as exc:
        raise ValueError(f"{stage}: could not start Bash launcher: {exc.strerror}") from exc
    if done.returncode != 0:
        raise ValueError(f"{stage}: Bash launcher exited with status {done.returncode}")
    if done.stderr or done.stdout not in (b"first-check:present\n", b"first-check:absent\n"):
        raise ValueError(f"{stage}: did not receive an exact first-check observation")
    return done.stdout == b"first-check:present\n"


def build_report(launcher: Sequence[str], form: str, *, root: Path | None = None) -> Report:
    if form not in FORMS:
        raise ValueError("expected script or command form")
    bash, prefix = _prefix(launcher)
    with TemporaryDirectory(prefix="rs-bash-seat-", dir=root) as raw:
        seat = Path(raw)
        (seat / "startup.env").write_text(STARTUP, encoding="ascii")
        if form == "script":
            (seat / "verify.sh").write_text(FIRST_CHECK, encoding="ascii")
            body = ("./verify.sh",)
        else:
            body = ("-c", FIRST_CHECK)
        if not _observe((bash, *body), seat, True, "positive control"):
            raise ValueError("positive control: plain Bash did not observe the startup marker")
        if _observe((*prefix, *body), seat, False, "negative control"):
            raise ValueError("negative control: marker present without BASH_ENV")
        sourced = _observe((*prefix, *body), seat, True, "selected launch")
    return {"schema": 1, "launcher": list(launcher), "form": form, "sourced_before_first_check": sourced, "ok": not sourced}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.launcher, args.form)
        if args.json:
            text = canon(report)
        else:
            verdict = "FOUND" if not report["ok"] else "NOT FOUND"
            text = f"{verdict}: inherited BASH_ENV marker at first check ({' '.join(report['launcher'])}, {report['form']} form)"
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


def _dst_invoke(args: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_observation(form: str, launcher: list[str], sourced: bool, strict: bool) -> str:
    args = ["--json", "--form", form, "--launcher", *launcher]
    code, stdout, stderr = _dst_invoke(["--strict", *args] if strict else args)
    assert code == int(strict and sourced) and not stderr
    report = json.loads(stdout)
    assert report["sourced_before_first_check"] is sourced and report["ok"] is (not sourced)
    assert report["form"] == form and report["launcher"] == launcher and report["schema"] == 1
    assert stdout == canon(report) + "\n"
    return stdout


def _dst_failed(responses: Sequence[subprocess.CompletedProcess[bytes] | Exception], stage: str) -> None:
    from unittest.mock import patch

    with patch.object(subprocess, "run", side_effect=responses):
        code, stdout, stderr = _dst_invoke(("--json", "--strict"))
    assert code == 2 and not stdout and stage in stderr


def _dst_faults() -> None:
    present = subprocess.CompletedProcess(["bash"], 0, b"first-check:present\n", b"")
    absent = subprocess.CompletedProcess(["bash"], 0, b"first-check:absent\n", b"")
    faults = (
        subprocess.CompletedProcess(["bash"], 0, b"first-check:", b""),
        subprocess.CompletedProcess(["bash"], 1, absent.stdout, b""),
        subprocess.CompletedProcess(["bash"], 0, absent.stdout, b"unexpected diagnostic"),
        subprocess.TimeoutExpired("bash", 1),
        FileNotFoundError(2, "not found"),
    )
    rng = random.Random(20261207)
    stages = ("positive control", "negative control", "selected launch")
    baseline = (present, absent)
    _dst_failed((absent,), stages[0])
    _dst_failed((present, present), stages[1])
    for fault in faults:
        stage = rng.randrange(len(stages))
        _dst_failed((*baseline[:stage], fault), stages[stage])


def _dst_cli(work: Path) -> None:
    code, stdout, stderr = _dst_invoke(("--help",))
    assert code == 0 and not stderr
    assert all(flag in stdout for flag in ("--json", "--strict", "--out", "--form", "--launcher"))
    for invalid in (("--form", "invalid"), ("--launcher",), ("--launcher", "bash", "-c"),
                    ("--launcher", "env", "-u", "HOME", "bash"), ("--launcher", "/bin/sh")):
        code, stdout, stderr = _dst_invoke(invalid)
        assert code == 2 and not stdout and "error:" in stderr
    code, stdout, stderr = _dst_invoke(())
    assert code == 0 and not stderr and stdout.startswith("FOUND:") and "first check" in stdout
    output = work / "nested" / "report.json"
    expected = _dst_observation("script", ["bash"], True, False)
    code, stdout, stderr = _dst_invoke(("--json", "--strict", "--out", str(output)))
    assert code == 1 and not stdout and not stderr
    assert output.read_text(encoding="utf-8") == expected


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    from unittest.mock import patch

    matrix = (
        (["bash"], True), (["bash", "--noprofile", "--norc"], True),
        (["bash", "-p"], False), (["bash", "--posix"], False),
        (["env", "-u", "BASH_ENV", "bash"], False), (["env", "-i", "bash"], False),
        (["bash", "-eu", "-o", "pipefail"], True),
    )
    with TemporaryDirectory(prefix="rs-bash-dst-", dir=root) as raw:
        work = Path(raw)
        ambient = {"BASH_ENV": str(work / "unused"), "RS_BASH_STARTUP_MARKER": "present", "SHELLOPTS": "noexec"}
        with patch("tempfile.tempdir", str(work)), patch.dict(os.environ, ambient):
            for form in FORMS:
                for launcher, sourced in matrix:
                    _dst_observation(form, launcher, sourced, True)
            _dst_faults()
            assert not any(work.iterdir())
            _dst_cli(work)


if __name__ == "__main__":
    raise SystemExit(main())
