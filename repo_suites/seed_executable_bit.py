from __future__ import annotations

import argparse
import json
import re
import stat
import subprocess
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict
from unittest.mock import patch

from . import rt_common
from .rt_common import canon, run_git, seed_commit

SCRIPT = "probe.sh"
EXPECTED_MODE = "100755"


class Report(TypedDict):
    directory: str
    script: str
    worktree_mode: str
    expected_mode: str
    recorded_mode: str
    ok: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seed_executable_bit",
        description="Create a disposable seed commit and inspect its shell script's Git tree mode.",
        epilog="Exit: 0 advisory or pass, 1 mode mismatch with --strict, 2 probe or output error.",
    )
    parser.add_argument("--dir", type=Path, default=Path("."), help="existing directory on the filesystem to probe (default: .)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if Git did not record the executable bit")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _recorded_mode(repo: Path, commit: str) -> str:
    raw = run_git(["ls-tree", "-z", commit, "--", SCRIPT], cwd=repo).stdout
    metadata, separator, path = raw.partition(b"\t")
    entry = re.fullmatch(rb"(100644|100755) blob [0-9a-f]{40}", metadata)
    if entry is None or not separator or path != SCRIPT.encode("ascii") + b"\x00":
        raise ValueError(f"missing or invalid Git tree entry for {SCRIPT}")
    return entry[1].decode("ascii")


def build_report(directory: Path) -> Report:
    assert isinstance(directory, Path)
    directory = directory.resolve(strict=True)
    with TemporaryDirectory(prefix=".rs-seed-mode-", dir=directory) as raw:
        repo = Path(raw)
        commit = seed_commit(repo, {SCRIPT: "#!/bin/sh\nexit 0\n"}, "seed: executable bit probe")
        recorded = _recorded_mode(repo, commit)
        worktree_mode = stat.S_IMODE((repo / SCRIPT).stat().st_mode)
    return {
        "directory": str(directory), "script": SCRIPT, "worktree_mode": f"{worktree_mode:04o}",
        "expected_mode": EXPECTED_MODE, "recorded_mode": recorded, "ok": recorded == EXPECTED_MODE,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.dir)
        status = "PASS" if report["ok"] else "FAIL"
        text = canon(report) if args.json else (
            f"{status} {report['directory']}: Git recorded {report['script']} as {report['recorded_mode']} "
            f"(expected {report['expected_mode']}; worktree permissions {report['worktree_mode']})"
        )
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_cli(*argv: str) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_filemode_fault(directory: Path, output: Path) -> None:
    env = rt_common.git_env(rt_common.SEED_NAME, rt_common.SEED_EMAIL)
    env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.filemode", GIT_CONFIG_VALUE_0="false")
    args = ("--dir", str(directory))
    with patch.object(rt_common, "git_env", return_value=env):
        code, text, err = _dst_cli(*args, "--json")
        report = json.loads(text)
        assert (code, err) == (0, "") and not report["ok"]
        assert report["recorded_mode"] == "100644" and report["expected_mode"] == "100755"
        assert _dst_cli(*args, "--strict", "--json", "--out", str(output)) == (1, "", "")
        assert output.read_text(encoding="utf-8") == text == canon(report) + "\n"
        code, text, err = _dst_cli(*args, "--strict")
        assert (code, err) == (1, "") and "Git recorded probe.sh as 100644 (expected 100755" in text


def _dst_read_failure(directory: Path) -> None:
    def fail_read(args: Sequence[str], *, cwd: Path) -> None:
        assert cwd.parent == directory and (cwd / ".git").is_dir()
        raise subprocess.TimeoutExpired(args, 1)

    with patch(f"{__name__}.run_git", side_effect=fail_read):
        code, text, err = _dst_cli("--dir", str(directory), "--json")
    assert (code, text) == (2, "") and "timed out" in err


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="seed-mode-dst-", dir=root) as raw:
        scratch = Path(raw).resolve()
        directory = scratch / "target fs"
        directory.mkdir()
        sentinel = directory / SCRIPT
        sentinel.write_bytes(b"not a seed")
        code, text, err = _dst_cli("--help")
        assert (code, err) == (0, "") and all(flag in text for flag in ("--dir", "--json", "--strict", "--out"))
        code, text, err = _dst_cli("--dir", str(directory), "--strict", "--json")
        report = json.loads(text)
        assert (code, err) == (0, "") and report["ok"] and report["directory"] == str(directory)
        assert report["script"] == SCRIPT and report["expected_mode"] == report["recorded_mode"] == "100755"
        _dst_filemode_fault(directory, scratch / "nested" / "report.json")
        _dst_read_failure(directory)
        code, text, err = _dst_cli("--dir", str(sentinel))
        assert (code, text) == (2, "") and "error:" in err
        assert list(directory.iterdir()) == [sentinel] and sentinel.read_bytes() == b"not a seed"


if __name__ == "__main__":
    raise SystemExit(main())
