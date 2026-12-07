from __future__ import annotations

import argparse
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import time
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import TypedDict

MAX_LINKS = 4_096
MAX_GIT_OUTPUT = 16 << 20
GIT_TIMEOUT = 5.0
_OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class Checkout(TypedDict):
    path: str
    expected: str | None
    actual: str | None
    status: str


class Report(TypedDict):
    ok: bool
    submodules: list[Checkout]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.submodule_checkout_check",
        description="Compare each gitlink in the superproject index with its local checkout HEAD, without fetching.",
        epilog="Exit codes: 0 all match, 1 checkout findings, 2 cannot inspect the superproject.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="superproject worktree root (default: current directory)")
    parser.add_argument("--json", action="store_true", help="print a machine-readable report")
    return parser


def _git_environment() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    env.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
    )
    return env


def _kill_process(process: subprocess.Popen[bytes]) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    try:
        process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=1.0)


def _bounded_output(process: subprocess.Popen[bytes], timeout: float) -> tuple[int, bytes, bytes]:
    assert process.stdout is not None and process.stderr is not None and timeout > 0
    deadline = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, stdout)
        selector.register(process.stderr, selectors.EVENT_READ, stderr)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process(process)
                raise ValueError("git command timed out")
            for key, _ in selector.select(remaining):
                chunk = os.read(key.fd, 65_536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                if len(stdout) + len(stderr) + len(chunk) > MAX_GIT_OUTPUT:
                    _kill_process(process)
                    raise ValueError("git output limit exceeded")
                key.data.extend(chunk)
    try:
        code = process.wait(timeout=max(0.001, deadline - time.monotonic()))
    except subprocess.TimeoutExpired as exc:
        _kill_process(process)
        raise ValueError("git command timed out") from exc
    return code, bytes(stdout), bytes(stderr)


def _run_git(root: Path, *args: str) -> bytes:
    assert root.is_absolute() and args
    argv = [
        "git", "--no-optional-locks", "-c", "core.fsmonitor=false",
        "--git-dir=.git", *args,
    ]
    with subprocess.Popen(
        argv, cwd=root, env=_git_environment(), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    ) as process:
        code, stdout, stderr = _bounded_output(process, GIT_TIMEOUT)
    if code != 0:
        raise ValueError(f"git {args[0]} failed: {stderr[-400:].decode('utf-8', 'replace').strip()}")
    return stdout


def _worktree(root: Path, *, read_head: bool) -> tuple[bytes, str | None]:
    mode = (root / ".git").lstat().st_mode
    if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
        raise ValueError("expected a .git file or directory")
    revision = ("--verify", "HEAD^{commit}") if read_head else ()
    raw = _run_git(root, "rev-parse", "--is-inside-work-tree", "--show-prefix", "--absolute-git-dir", *revision)
    prefix = b"true\n\n"
    if not raw.startswith(prefix) or not raw.endswith(b"\n"):
        raise ValueError("not a Git worktree root")
    gitdir = raw[len(prefix):-1]
    head = None
    if read_head:
        gitdir, _, oid = gitdir.rpartition(b"\n")
        if not _OID.fullmatch(oid):
            raise ValueError("invalid checkout HEAD")
        head = oid.decode("ascii")
    assert os.path.isabs(gitdir)
    return gitdir, head


def _validate_path(raw: bytes) -> None:
    parts = raw.split(b"/")
    if not raw or raw.startswith(b"/") or any(
        part in (b"", b".", b"..") or part.lower() == b".git" for part in parts
    ):
        raise ValueError("invalid gitlink path in index")


def _parse_index(raw: bytes) -> dict[bytes, str | None]:
    assert len(raw) <= MAX_GIT_OUTPUT
    if raw and not raw.endswith(b"\0"):
        raise ValueError("truncated git index listing")
    links: dict[bytes, str | None] = {}
    for record in raw.split(b"\0"):
        if not record.startswith(b"160000 "):
            continue
        metadata, path = record.split(b"\t", 1)
        _, oid, stage = metadata.split(b" ")
        if stage not in (b"0", b"1", b"2", b"3") or not _OID.fullmatch(oid):
            raise ValueError("invalid gitlink index entry")
        _validate_path(path)
        links[path] = oid.decode("ascii") if stage == b"0" else None
        if len(links) > MAX_LINKS:
            raise ValueError("gitlink limit exceeded")
    assert len(links) <= MAX_LINKS
    return links


def _result(path: bytes, expected: str | None, actual: str | None, status: str) -> Checkout:
    assert status in ("ok", "missing_worktree", "wrong_commit", "unreadable", "unmerged")
    assert (status in ("ok", "wrong_commit")) == (actual is not None)
    assert (status == "unmerged") == (expected is None)
    return {"path": os.fsdecode(path), "expected": expected, "actual": actual, "status": status}


def _inspect_checkout(root: Path, super_gitdir: bytes, path: bytes, expected: str) -> Checkout:
    current = root
    try:
        for part in os.fsdecode(path).split("/"):
            current = current / part
            if not stat.S_ISDIR(current.lstat().st_mode):
                return _result(path, expected, None, "missing_worktree")
        gitdir, actual = _worktree(current, read_head=True)
    except FileNotFoundError:
        return _result(path, expected, None, "missing_worktree")
    except (OSError, ValueError):
        return _result(path, expected, None, "unreadable")
    assert actual is not None
    if gitdir == super_gitdir:
        return _result(path, expected, None, "unreadable")
    return _result(path, expected, actual, "ok" if actual == expected else "wrong_commit")


def check_submodules(root: Path) -> Report:
    assert isinstance(root, Path)
    root = root.absolute()
    try:
        super_gitdir, _ = _worktree(root, read_head=False)
        links = _parse_index(_run_git(root, "ls-files", "--stage", "-z", "--"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read superproject: {exc}") from exc
    rows: list[Checkout] = []
    for path, expected in sorted(links.items()):
        if expected is None:
            rows.append(_result(path, None, None, "unmerged"))
        else:
            rows.append(_inspect_checkout(root, super_gitdir, path, expected))
    assert len(rows) == len(links) <= MAX_LINKS
    return {"ok": all(row["status"] == "ok" for row in rows), "submodules": rows}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check_submodules(args.root)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    else:
        print(f"Submodule checkouts: {len(report['submodules'])}; {'PASS' if report['ok'] else 'FAIL'}")
        for row in report["submodules"]:
            print(f"{ascii(row['path'])}: {row['status']} expected={row['expected'] or '-'} actual={row['actual'] or '-'}")
    return 0 if report["ok"] else 1


def _dst_git(cwd: Path, *args: str) -> str:
    env = _git_environment()
    env.update(GIT_AUTHOR_DATE="2001-01-01T00:00:00Z", GIT_COMMITTER_DATE="2001-01-01T00:00:00Z")
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, timeout=10.0, check=False,
    )
    assert done.returncode == 0, (args, done.stderr[-400:])
    assert len(done.stdout) + len(done.stderr) <= MAX_GIT_OUTPUT
    return done.stdout.strip().decode("ascii")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root = root / "superproject"
    root.mkdir(parents=True)
    _dst_git(root, "init", "-q")
    child = root / "dep"
    child.mkdir()
    _dst_git(child, "init", "-q")
    revisions = []
    for label in ("first", "second"):
        _dst_git(child, "-c", "user.name=DST", "-c", "user.email=dst@example.invalid",
                 "commit", "--allow-empty", "-qm", label)
        revisions.append(_dst_git(child, "rev-parse", "HEAD"))
    first, second = revisions
    assert first != second
    for pin, status in ((second, "ok"), (first, "wrong_commit")):
        _dst_git(root, "update-index", "--add", "--cacheinfo", f"160000,{pin},dep")
        report = check_submodules(root)
        assert report["ok"] == (pin == second)
        assert report["submodules"] == [{"path": "dep", "expected": pin, "actual": second, "status": status}]
    child.rename(root / "elsewhere")
    child.mkdir()
    assert check_submodules(root) == {
        "ok": False,
        "submodules": [{"path": "dep", "expected": first, "actual": None, "status": "missing_worktree"}],
    }


if __name__ == "__main__":
    raise SystemExit(main())
