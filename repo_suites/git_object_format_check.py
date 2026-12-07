from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from .git_alternate_dependency import _git
from .rt_common import ZERO_SHA, canon


class Report(TypedDict):
    object_format: str
    oid_length: int
    required_oid_length: int
    ok: bool
    message: str


def build_report(repo: Path) -> Report:
    assert isinstance(repo, Path)
    repo = repo.resolve(strict=True)
    if not repo.is_dir():
        raise ValueError(f"not a repository directory: {repo}")
    gitdir = repo / ".git" if (repo / ".git").exists() else repo
    raw = _git(gitdir, "rev-parse", "--show-object-format=storage")
    if raw not in (b"sha1\n", b"sha256\n"):
        raise ValueError(f"unexpected Git storage object format: {raw[:128]!r}")
    object_format = raw[:-1].decode("ascii")
    oid_length = 40 if object_format == "sha1" else 64
    required_oid_length = len(ZERO_SHA)
    ok = oid_length == required_oid_length
    compatibility = "compatible" if ok else "incompatible"
    return {
        "object_format": object_format,
        "oid_length": oid_length,
        "required_oid_length": required_oid_length,
        "ok": ok,
        "message": (
            f"Git storage format {object_format} uses {oid_length}-character object IDs; "
            f"the repo_suites runtime requires {required_oid_length} characters ({compatibility})."
        ),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.git_object_format_check",
        description="Check whether a repository's stored Git object IDs are compatible with repo_suites.",
        epilog="Exit: 0 advisory or compatible, 1 incompatible with --strict, 2 cannot inspect or emit report.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="worktree root or bare repository")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 on incompatibility")
    parser.add_argument("--out", type=Path, help="write report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo)
        rendered = canon(report) if args.json else report["message"]
        if args.out is None:
            print(rendered, flush=True)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_cli(*argv: str) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_repositories(root: Path) -> tuple[Path, Path]:
    from .submodule_checkout_check import _dst_git

    sha1, sha256 = root / "work tree", root / "bare.git"
    _dst_git(root, "init", "-q", "--template=", "--object-format=sha1", str(sha1))
    _dst_git(root, "init", "-q", "--template=", "--bare", "--object-format=sha256", str(sha256))
    empty = build_report(sha1)
    assert empty["ok"] and empty["object_format"] == "sha1"
    assert empty["oid_length"] == empty["required_oid_length"] == 40
    _dst_git(sha1, "-c", "user.name=DST", "-c", "user.email=dst@invalid", "commit", "-q", "--allow-empty", "-m", "seed")
    linked = root / "linked"
    _dst_git(sha1, "worktree", "add", "-q", "--detach", str(linked))
    linked_report = build_report(linked)
    assert linked_report["ok"] and linked_report["object_format"] == "sha1"
    return sha1, sha256


def _dst_reports(root: Path, sha1: Path, sha256: Path) -> None:
    from unittest.mock import patch

    code, help_text, err = _dst_cli("--help")
    assert code == 0 and not err
    assert all(flag in help_text for flag in ("--repo", "--json", "--strict", "--out"))
    with patch.dict(os.environ, GIT_DIR=str(sha1 / ".git")):
        code, text, err = _dst_cli("--repo", str(sha256), "--json")
    assert code == 0 and not err
    report = json.loads(text)
    assert report["ok"] is False and report["object_format"] == "sha256"
    assert report["oid_length"] == 64 and report["required_oid_length"] == 40
    assert text == canon(report) + "\n"
    out = root / "nested" / "report.json"
    assert _dst_cli("--repo", str(sha256), "--strict", "--json", "--out", str(out)) == (1, "", "")
    assert out.read_text(encoding="utf-8") == text
    code, text, err = _dst_cli("--repo", str(sha256), "--strict")
    assert code == 1 and not err and "64" in text and "40" in text
    code, text, err = _dst_cli("--repo", str(sha1), "--strict", "--json")
    assert code == 0 and not err and json.loads(text)["ok"] is True


def _dst_faults(repo: Path) -> None:
    from unittest.mock import patch

    nested = repo / "not-a-repository"
    nested.mkdir()
    code, text, err = _dst_cli("--repo", str(nested), "--json")
    assert code == 2 and not text and "error:" in err
    code, text, err = _dst_cli("--repo", str(repo), "--out", str(nested))
    assert code == 2 and not text and "error:" in err
    for raw in (b"--show-object-format=storage\n", b"sha1\nsha256\n"):
        with patch(f"{__name__}._git", return_value=raw):
            code, text, err = _dst_cli("--repo", str(repo), "--strict")
        assert code == 2 and not text and "error:" in err


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="object-format-dst-", dir=root) as raw:
        scratch = Path(raw).resolve()
        sha1, sha256 = _dst_repositories(scratch)
        _dst_reports(scratch, sha1, sha256)
        _dst_faults(sha1)


if __name__ == "__main__":
    raise SystemExit(main())
