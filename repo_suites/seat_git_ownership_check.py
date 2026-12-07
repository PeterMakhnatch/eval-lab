from __future__ import annotations

import argparse
import json
import os
import pwd
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from .rt_common import canon


def _account(seat_user: str) -> pwd.struct_passwd:
    if seat_user.isascii() and seat_user.isdecimal():
        return pwd.getpwuid(int(seat_user))
    return pwd.getpwnam(seat_user)


def _same_user(account: pwd.struct_passwd) -> bool:
    return os.getuid() == os.geteuid() == account.pw_uid


def _git_environment(account: pwd.struct_passwd, same_user: bool) -> dict[str, str]:
    home = os.environ.get("HOME", "") if same_user else ""
    if not os.path.isabs(home):
        home = account.pw_dir
    if not os.path.isabs(home):
        raise ValueError("Seat user has no absolute home directory")
    env = {
        "PATH": os.defpath,
        "HOME": home,
        "USER": account.pw_name,
        "LOGNAME": account.pw_name,
        "LC_ALL": "C",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    xdg = os.environ.get("XDG_CONFIG_HOME", "") if same_user else ""
    if os.path.isabs(xdg):
        env["XDG_CONFIG_HOME"] = xdg
    return env


def _run_git(repo: Path, account: pwd.struct_passwd) -> subprocess.CompletedProcess[bytes]:
    assert repo.is_absolute()
    same_user = _same_user(account)
    if not same_user and os.geteuid() != 0:
        raise PermissionError("Cannot assume the seat user's identity")
    groups = None if same_user else os.getgrouplist(account.pw_name, account.pw_gid)
    env = _git_environment(account, same_user)
    env["GIT_CEILING_DIRECTORIES"] = str(repo.parent)
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "core.hooksPath=/dev/null",
            "rev-parse",
            "--is-inside-work-tree",
            "--show-prefix",
        ],
        cwd="/",
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=5,
        env=env,
        user=None if same_user else account.pw_uid,
        group=None if same_user else account.pw_gid,
        extra_groups=groups,
    )


def _has_git_marker(repo: Path) -> bool:
    try:
        (repo / ".git").lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _classify_git(repo: Path, result: subprocess.CompletedProcess[bytes]) -> tuple[str, str]:
    missing = ("missing_checkout", "No Git worktree checkout at the requested path.")
    invalid = ("probe_error", "Git did not identify the requested checkout reliably.")
    if result.returncode == 0 and not result.stderr:
        if result.stdout == b"true\n\n":
            if _has_git_marker(repo):
                return "ok", "Git accepts ownership of the checkout for the seat user."
            return missing
        if result.stdout == b"false\n\n":
            return missing
        if result.stdout.startswith(b"true\n") and result.stdout[5:].endswith(b"/\n"):
            return invalid if _has_git_marker(repo) else missing
        return invalid
    if result.returncode != 128 or result.stdout:
        return invalid
    stderr = result.stderr
    if stderr.startswith(b"fatal: detected dubious ownership in repository at "):
        if not _has_git_marker(repo):
            return missing
        path = os.fsencode(repo.resolve(strict=True))
        expected = b"fatal: detected dubious ownership in repository at '" + path + b"'\n"
        if stderr.startswith(expected):
            return "dubious_ownership", "Git rejects checkout ownership for the seat user."
        return invalid
    if stderr == b"fatal: not a git repository (or any of the parent directories): .git\n" or (
        stderr.startswith(b"fatal: not a git repository (or any parent up to mount point ")
        and stderr.endswith(b"\nStopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n")
    ):
        return invalid if _has_git_marker(repo) else missing
    chdir_error = b"fatal: cannot change to '" + os.fsencode(repo) + b"': "
    if stderr in (chdir_error + b"No such file or directory\n", chdir_error + b"Not a directory\n"):
        return missing
    if stderr == chdir_error + b"Permission denied\n":
        return "probe_error", "The seat user cannot access the requested directory."
    return invalid


def _report(repo: Path, seat_user: str, status: str, detail: str) -> dict[str, object]:
    return {
        "schema": 1,
        "repo": str(repo),
        "seat_user": seat_user,
        "status": status,
        "ok": status == "ok",
        "detail": detail,
    }


def probe(repo: Path, seat_user: str) -> dict[str, object]:
    repo = repo.absolute()
    try:
        account = _account(seat_user)
    except (KeyError, OverflowError, ValueError, OSError):
        return _report(repo, seat_user, "probe_error", "Cannot resolve the seat user's Unix account.")
    try:
        result = _run_git(repo, account)
        status, detail = _classify_git(repo, result)
    except subprocess.TimeoutExpired:
        status, detail = "probe_error", "Git ownership probe timed out."
    except PermissionError:
        status, detail = "probe_error", "Permission denied during the Git ownership probe."
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        status, detail = "probe_error", "Cannot run the Git ownership probe for the seat user."
    return _report(repo, seat_user, status, detail)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seat_git_ownership_check",
        description="Check Git ownership inside the seat's filesystem namespace without changing Git config.",
    )
    parser.add_argument("--repo", type=Path, default=Path("/workspace/repo"), help="expected checkout root")
    parser.add_argument(
        "--seat-user", required=True, metavar="ACCOUNT",
        help="Unix account name or UID; run as this account or as root to switch users",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless the seat can use the checkout")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = probe(args.repo, args.seat_user)
        text = canon(report) if args.json else (
            f"{report['status']}: seat_user={report['seat_user']!r} repo={report['repo']!r}: {report['detail']}"
        )
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_check(repo: Path, seat_user: str, status: str) -> dict[str, object]:
    report = probe(repo, seat_user)
    assert report["schema"] == 1
    assert report["repo"] == str(repo.absolute()) and report["seat_user"] == seat_user
    assert report["status"] == status and report["ok"] is (status == "ok"), report
    return report


def _dst_git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        check=True, capture_output=True, timeout=2,
    )


def _dst_fixtures(base: Path, seat_user: str) -> tuple[Path, Path]:
    repo = base / "checkout with spaces"
    repo.mkdir()
    plain = base / "plain"
    plain.mkdir()
    _dst_check(base / "absent", seat_user, "missing_checkout")
    _dst_check(plain, seat_user, "missing_checkout")
    _dst_git(repo, "init", "--template=")
    _dst_check(repo, seat_user, "ok")
    _dst_check(repo, str(os.geteuid()), "ok")
    assert not (repo / ".git/index").exists()
    nested = repo / "nested"
    nested.mkdir()
    _dst_check(nested, seat_user, "missing_checkout")
    with patch.dict(os.environ, {"GIT_DIR": str(repo / ".git"), "GIT_WORK_TREE": str(plain)}):
        _dst_check(plain, seat_user, "missing_checkout")
    bare = base / "bare"
    bare.mkdir()
    _dst_git(bare, "init", "--bare", "--template=")
    _dst_check(bare, seat_user, "missing_checkout")
    (repo / "tracked").write_text("owned\n", encoding="utf-8")
    _dst_git(repo, "add", "tracked")
    _dst_git(repo, "commit", "--no-gpg-sign", "-m", "fixture")
    _dst_check(repo, seat_user, "ok")
    linked = base / "linked"
    _dst_git(repo, "worktree", "add", "--detach", str(linked))
    assert (linked / ".git").is_file()
    _dst_check(linked, seat_user, "ok")
    _dst_check(repo, "", "probe_error")
    return repo, plain


def _dst_faults(repo: Path, plain: Path, seat_user: str) -> None:
    nonrepo = b"fatal: not a git repository (or any of the parent directories): .git\n"
    outcomes = (
        (plain, 128, b"", nonrepo, "missing_checkout"),
        (repo, 128, b"", nonrepo, "probe_error"),
        (repo, 128, b"", b"fatal: unrelated failure mentioning dubious ownership\n", "probe_error"),
        (repo, 0, b"unexpected\n", b"", "probe_error"),
    )
    for target, code, stdout, stderr, status in outcomes:
        result = subprocess.CompletedProcess(["git"], code, stdout=stdout, stderr=stderr)
        with patch.object(subprocess, "run", return_value=result) as run:
            _dst_check(target, seat_user, status)
        assert run.call_count == 1
    for fault in (subprocess.TimeoutExpired(["git"], 1), FileNotFoundError("git unavailable")):
        with patch.object(subprocess, "run", side_effect=fault) as run:
            _dst_check(repo, seat_user, "probe_error")
        assert run.call_count == 1


def _dst_main(argv: list[str], code: int) -> str:
    stream = StringIO()
    with redirect_stdout(stream):
        assert main(argv) == code
    return stream.getvalue()


def _dst_cli(base: Path, repo: Path, seat_user: str) -> None:
    stream = StringIO()
    with redirect_stdout(stream):
        try:
            main(["--help"])
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("--help must exit")
    for flag in ("--seat-user", "--repo", "--json", "--strict", "--out"):
        assert flag in stream.getvalue()
    args = ["--seat-user", seat_user, "--repo", str(repo)]
    report = _dst_check(repo, seat_user, "ok")
    payload = _dst_main([*args, "--json", "--strict"], 0)
    assert payload == canon(report) + "\n"
    output = base / "reports" / "report.json"
    assert _dst_main([*args, "--json", "--strict", "--out", str(output)], 0) == ""
    assert output.read_text(encoding="utf-8") == payload
    missing = ["--seat-user", seat_user, "--repo", str(base / "missing")]
    assert "missing_checkout" in _dst_main(missing, 0)
    assert _dst_main([*missing, "--strict", "--out", str(output)], 1) == ""
    assert "missing_checkout" in output.read_text(encoding="utf-8")


def _dst_ownership(repo: Path, seat_user: str, home: Path) -> None:
    git_env = _git_environment

    def foreign_owner(account: pwd.struct_passwd, same_user: bool) -> dict[str, str]:
        env = git_env(account, same_user)
        return {**env, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1", "GIT_CONFIG_NOSYSTEM": "1"}

    args = ["--repo", str(repo), "--seat-user", seat_user, "--strict", "--json"]
    with patch(f"{__name__}._git_environment", side_effect=foreign_owner):
        config = home / ".gitconfig"
        original = config.read_bytes()
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
                                     "GIT_CONFIG_VALUE_0": "*"}):
            assert json.loads(_dst_main(args, 1))["status"] == "dubious_ownership"
        assert config.read_bytes() == original
        trusted = home / "trusted"
        trusted.mkdir()
        fixture = trusted / ".gitconfig"
        fixture.write_text(f"[safe]\n\tdirectory = {repo}\n", encoding="utf-8")
        before = fixture.read_bytes()
        with patch.dict(os.environ, {"HOME": str(trusted)}):
            _dst_check(repo, seat_user, "ok")
        assert fixture.read_bytes() == before


def _dst_switch(seat_user: str) -> None:
    if os.geteuid() != 0:
        return
    try:
        account = pwd.getpwnam("nobody")
    except KeyError:
        return
    assert account.pw_uid != 0
    with tempfile.TemporaryDirectory(prefix="rs-seat-switch-", dir="/tmp") as raw:
        base = Path(raw).resolve()
        base.chmod(0o755)
        private = base / "private"
        private.mkdir(mode=0o700)
        _dst_git(private, "init", "--template=")
        _dst_check(private, seat_user, "ok")
        _dst_check(private, account.pw_name, "probe_error")
        owned = base / "seat-owned"
        owned.mkdir(mode=0o700)
        try:
            os.chown(owned, account.pw_uid, account.pw_gid)
            subprocess.run(
                ["git", "init", "--template=", str(owned)], cwd="/",
                env={"PATH": os.defpath, "HOME": str(owned), "GIT_CONFIG_NOSYSTEM": "1"},
                user=account.pw_uid, group=account.pw_gid, extra_groups=[],
                check=True, capture_output=True, timeout=2,
            )
        except PermissionError:
            return
        _dst_check(owned, str(account.pw_uid), "ok")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    seat_user = pwd.getpwuid(os.geteuid()).pw_name
    with tempfile.TemporaryDirectory(prefix="rs-seat-git-dst-", dir=root) as raw:
        base = Path(raw).resolve()
        home = base / "home"
        home.mkdir()
        config = home / ".gitconfig"
        config.write_text("[user]\n\tname = fixture\n\temail = fixture@example.invalid\n", encoding="utf-8")
        env = {"PATH": os.defpath, "LC_ALL": "C", "HOME": str(home), "XDG_CONFIG_HOME": str(home),
               "GIT_CONFIG_NOSYSTEM": "1"}
        config_before = (config.read_bytes(), config.stat().st_mtime_ns)
        with patch.dict(os.environ, env, clear=True):
            repo, plain = _dst_fixtures(base, seat_user)
            tracked = (repo / ".git/config", repo / ".git/HEAD", repo / ".git/index")
            before = tuple((path.read_bytes(), path.stat().st_mtime_ns) for path in tracked)
            _dst_faults(repo, plain, seat_user)
            _dst_cli(base, repo, seat_user)
            _dst_ownership(repo, seat_user, home)
            _dst_switch(seat_user)
            assert tuple((path.read_bytes(), path.stat().st_mtime_ns) for path in tracked) == before
            assert (config.read_bytes(), config.stat().st_mtime_ns) == config_before


if __name__ == "__main__":
    raise SystemExit(main())
