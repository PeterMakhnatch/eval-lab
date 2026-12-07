from __future__ import annotations

import argparse
import errno
import io
import json
import os
import random
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, normalize_claim, run_git

MAX_FILES = 256
MAX_FILE_BYTES = 8 << 20
GIT_TIMEOUT = 30.0
_OID_RE = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_REGULAR_MODES = (b"100644", b"100755")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _environment() -> dict[str, str]:
    env = git_env(SEED_NAME, SEED_EMAIL)
    env.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_LITERAL_PATHSPECS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    return env


def _git(root: Path, env: Mapping[str, str], *args: str) -> bytes:
    assert args
    try:
        proc = run_git(args, cwd=root, env=env, timeout=GIT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out") from None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise RuntimeError(f"could not run git {args[0]}") from None
    if proc.returncode:
        raise RuntimeError(f"git {args[0]} failed ({proc.returncode})")
    return proc.stdout


def _snapshot(repo: Path, env: Mapping[str, str]) -> tuple[Path, str]:
    top = _git(repo, env, "rev-parse", "--show-toplevel")
    root = Path(os.fsdecode(top.removesuffix(b"\n")))
    if not root.is_absolute() or b"\0" in top:
        raise RuntimeError("could not resolve the repository root")
    raw_head = _git(root, env, "rev-parse", "--verify", "HEAD^{commit}").strip()
    if not _OID_RE.fullmatch(raw_head):
        raise RuntimeError("could not resolve an immutable HEAD commit")
    return root, raw_head.decode("ascii")


def _normalize_paths(paths: Sequence[str]) -> list[str]:
    if isinstance(paths, (str, bytes)) or not 0 < len(paths) <= MAX_FILES:
        raise ValueError(f"expected 1 to {MAX_FILES} file paths")
    selected = set()
    for raw in paths:
        path = normalize_claim(raw)
        if path is None or path.endswith("/") or any(
            part.casefold() == ".git" for part in path.split("/")
        ):
            raise ValueError("expected a repository-relative file path")
        selected.add(path)
    return sorted(selected)


def _entry(
    root: Path, env: Mapping[str, str], head: str, path: str
) -> tuple[str, int] | str:
    raw = _git(root, env, "ls-tree", "-zl", "--full-tree", head, "--", path)
    if not raw:
        return "not_committed"
    metadata, separator, name = raw.partition(b"\t")
    fields = metadata.split()
    if not separator or name != os.fsencode(path) + b"\0" or len(fields) != 4:
        raise RuntimeError("unexpected git ls-tree output")
    mode, kind, oid, size = fields
    if not _OID_RE.fullmatch(oid):
        raise RuntimeError("unexpected git object id")
    if mode not in _REGULAR_MODES or kind != b"blob":
        return "not_regular"
    if not size.isdigit() or len(size) > 20:
        raise RuntimeError("committed file object is unavailable")
    return oid.decode("ascii"), int(size)


def _read_checkout(root_fd: int, path: str) -> bytes | str:
    parts = path.split("/")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        with ExitStack() as stack:
            parent = root_fd
            for part in parts[:-1]:
                parent = os.open(part, _DIRECTORY_FLAGS, dir_fd=parent)
                stack.callback(os.close, parent)
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                return "not_regular"
            fd = os.open(parts[-1], flags, dir_fd=parent)
            stack.callback(os.close, fd)
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                return "not_regular"
            if not os.path.samestat(info, opened):
                raise RuntimeError("checkout file changed while opening")
            size = opened.st_size
            assert size >= 0
            if size > MAX_FILE_BYTES:
                return "too_large"
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(size + 1)
                final_size = os.fstat(fd).st_size
            if final_size > MAX_FILE_BYTES or len(data) > MAX_FILE_BYTES:
                return "too_large"
            if len(data) != size or final_size != size:
                raise RuntimeError("checkout file changed while reading")
            return data
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return "not_regular"
        raise RuntimeError("could not inspect checkout file") from None


def _status(root: Path, root_fd: int, env: Mapping[str, str], head: str, path: str) -> str:
    entry = _entry(root, env, head, path)
    if isinstance(entry, str):
        return entry
    oid, size = entry
    if size > MAX_FILE_BYTES:
        return "too_large"
    actual = _read_checkout(root_fd, path)
    if isinstance(actual, str):
        return actual
    expected = _git(root, env, "cat-file", "blob", oid)
    if len(expected) != size:
        raise RuntimeError("unexpected git blob size")
    if actual == expected:
        return "identical"
    if actual.replace(b"\r\n", b"\n") == expected.replace(b"\r\n", b"\n"):
        return "eol_only"
    return "content_changed"


def build_report(repo: Path, paths: Sequence[str]) -> dict[str, Any]:
    if not isinstance(repo, Path):
        raise ValueError("repository must be a path")
    selected = _normalize_paths(paths)
    env = _environment()
    root, head = _snapshot(repo, env)
    try:
        root_fd = os.open(root, _DIRECTORY_FLAGS)
    except OSError:
        raise RuntimeError("could not open repository root") from None
    try:
        rows = [
            {"path": path, "status": _status(root, root_fd, env, head, path)}
            for path in selected
        ]
    finally:
        os.close(root_fd)
    return {
        "repo": str(root),
        "head": head,
        "ok": all(row["status"] == "identical" for row in rows),
        "files": rows,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.checkout_eol_check",
        description="Compare selected checkout files with their raw HEAD blobs, without showing file contents.",
        epilog="eol_only means the bytes differ but match after replacing CRLF with LF on both sides.",
    )
    parser.add_argument(
        "--repo", type=Path, default=Path("."),
        help="seat worktree or directory inside it (default: current directory)",
    )
    parser.add_argument(
        "--file", "--path", metavar="PATH", action="append", required=True,
        help=f"literal path from the worktree root; repeat for up to {MAX_FILES} files, "
             f"each at most {MAX_FILE_BYTES >> 20} MiB",
    )
    parser.add_argument("--json", action="store_true", help="print canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every selected file is byte-identical")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _text_report(report: dict[str, Any]) -> str:
    rows = report["files"]
    lines = [f"HEAD {report['head']} ({len(rows)} selected)"]
    lines.extend(f"{row['status']}\t{row['path']}" for row in rows)
    return "\n".join(lines)


def _write_report(out: Path, report: dict[str, Any], payload: str) -> None:
    target = out.parent.resolve() / out.name
    if ".git" in target.parts or target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("--out must name a regular report file outside Git metadata")
    root = Path(report["repo"])
    for row in report["files"]:
        selected = root / row["path"]
        if target.is_relative_to(selected) or selected.is_relative_to(target):
            raise ValueError("--out conflicts with a selected file")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        staged = Path(temporary) / "report"
        staged.write_text(payload, encoding="utf-8", newline="\n")
        staged.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, args.file)
        payload = (canon(report) if args.json else _text_report(report)) + "\n"
        if args.out is not None:
            _write_report(args.out, report, payload)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(payload)
    return int(args.strict and not report["ok"])


_DST_SENTINEL = "SECRET-SENTINEL-7d3f91c4"
_DST_CASES = (
    ("same.txt", b"a\nb\n", b"a\nb\n", "identical"),
    ("same.bin", b"\x00\r\n\xff\n", b"\x00\r\n\xff\n", "identical"),
    ("lf_to_crlf.txt", b"a\nb\n", b"a\r\nb\r\n", "eol_only"),
    ("crlf_to_lf.txt", b"a\r\nb\r\n", b"a\nb\n", "eol_only"),
    ("mixed.txt", b"a\r\nb\nc\r\n", b"a\nb\r\nc\n", "eol_only"),
    ("nested/glob[ab].txt", b"a\r\n", b"a\n", "eol_only"),
    ("bin_eol.dat", b"\x00\xff\r\n\x80\r", b"\x00\xff\n\x80\r", "eol_only"),
    ("nested/deep/n.txt", b"x\n", b"x\r\n", "eol_only"),
    ("staged_mod.txt", b"a\n", b"a\r\n", "eol_only"),
    ("text_edit.txt", b"a\nb\n", b"a\nB\n", "content_changed"),
    ("lone_cr.txt", b"a\rb\n", b"a\nb\n", "content_changed"),
    ("double_cr.txt", b"a\r\r\nb\n", b"a\r\nb\n", "content_changed"),
    ("final_nl.txt", b"a\nb\n", b"a\nb", "content_changed"),
    ("final_crlf.txt", b"a\r\n", b"a", "content_changed"),
    ("bin_edit.dat", b"\x00\xff\x80", b"\x00\xfe\x80", "content_changed"),
    ("missing.txt", b"m\n", None, "missing"),
    ("link.txt", b"a\n", "link", "not_regular"),
    ("dir_swap.txt", b"a\n", "dir", "not_regular"),
    ("large.txt", b"a\n", "large", "too_large"),
    ("untracked.txt", None, b"u\n", "not_committed"),
    ("staged_new.txt", None, b"n\n", "not_committed"),
)


def _dst_fixture(repo: Path) -> tuple[dict[str, str], str]:
    assert not repo.exists()
    repo.mkdir()
    sent = _DST_SENTINEL.encode() + b"\n"
    run_git(["init", "-q", "-b", "main"], cwd=repo)
    for name, head, _, _ in _DST_CASES:
        if head is not None:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_bytes(sent + head)
    run_git(["add", "-A", "-f", "."], cwd=repo)
    run_git(["commit", "-q", "-m", "dst"], cwd=repo)
    oid = run_git(["rev-parse", "HEAD"], cwd=repo).stdout.decode("ascii").strip()
    for name, _, wt, _ in _DST_CASES:
        path = repo / name
        if wt is None or isinstance(wt, str):
            path.unlink()
        if wt == "link":
            path.symlink_to("same.txt")
        elif wt == "dir":
            path.mkdir()
        elif wt == "large":
            with path.open("wb") as stream:
                stream.truncate(MAX_FILE_BYTES + 1)
        elif isinstance(wt, bytes):
            path.write_bytes(sent + wt)
    run_git(["add", "staged_mod.txt", "staged_new.txt"], cwd=repo)
    return {name: status for name, _, _, status in _DST_CASES}, oid


def _dst_state(repo: Path) -> list[bytes]:
    commands = (
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        ["ls-files", "-s", "-z"],
        ["rev-parse", "HEAD"],
    )
    return [run_git(args, cwd=repo).stdout for args in commands]


def _dst_cli(seen: list[str], *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    seen.extend((out.getvalue(), err.getvalue()))
    return code, out.getvalue(), err.getvalue()


def _dst_cli_checks(root: Path, repo: Path, seen: list[str]) -> None:
    subset = ["same.txt", "lf_to_crlf.txt", "text_edit.txt"]
    args = ["--repo", str(repo)] + [item for name in subset for item in ("--file", name)]
    want = build_report(repo, subset)
    code, out, err = _dst_cli(seen, *args, "--json")
    assert (code, err) == (0, "") and out == canon(want) + "\n"
    assert _dst_cli(seen, *args, "--json", "--strict") == (1, out, "")
    code, text, err = _dst_cli(seen, *args)
    assert (code, err) == (0, "") and not text.lstrip().startswith("{")
    assert all(r["path"] in text and r["status"] in text for r in want["files"])
    for flag, sink in (("--json", root / "out.json"), ("", root / "out.txt")):
        shown = _dst_cli(seen, *args, *([flag] if flag else []), "--out", str(sink))
        assert shown[0] == 0 and sink.read_bytes() == shown[1].encode()
        seen.append(sink.read_text())
    ok = ["--path", "same.txt", "--file", "same.bin", "--strict", "--json"]
    code, out, err = _dst_cli(seen, "--repo", str(repo / "nested"), *ok)
    paths = [r["path"] for r in json.loads(out)["files"]]
    assert (code, err, paths) == (0, "", ["same.bin", "same.txt"])
    with chdir(repo / "nested" / "deep"):
        code, out, err = _dst_cli(seen, "--file", "nested/deep/n.txt", "--json")
    assert (code, err) == (0, "")
    assert [r["status"] for r in json.loads(out)["files"]] == ["eol_only"]
    code, out, err = _dst_cli(seen, "--help")
    flags = ("--repo", "--file", "--path", "--json", "--strict", "--out")
    assert (code, err) == (0, "") and all(flag in out for flag in flags)


def _dst_failures(root: Path, repo: Path, seen: list[str]) -> None:
    unsafe = ("../x", "/etc/passwd", ".git/config", "a\\b", "nested/", "a//b", "./same.txt", "c:x")
    (root / "unborn").mkdir()
    run_git(["init", "-q"], cwd=root / "unborn")
    runs = [["--repo", str(repo), "--file", path] for path in unsafe]
    runs += [["--repo", str(repo)], ["--bogus"], ["--repo", str(repo), "--file", "same.txt", "--out"]]
    runs += [["--repo", str(root / name), "--file", "same.txt"] for name in ("unborn", "nope")]
    for argv in runs:
        code, out, err = _dst_cli(seen, *argv)
        assert code == 2 and out == "" and "error" in err, argv
    sink = root / "never.json"
    assert _dst_cli(seen, "--repo", str(repo), "--file", "../x", "--out", str(sink))[0] == 2
    assert not sink.exists()
    target, original = repo / "same.txt", (repo / "same.txt").read_bytes()
    code, out, err = _dst_cli(seen, "--repo", str(repo), "--file", "same.txt", "--out", str(target))
    assert code == 2 and out == "" and "error" in err and target.read_bytes() == original


def _dst_faults(repo: Path, seen: list[str]) -> None:
    rng = random.Random(4741)
    real_git = run_git
    names = ("same.txt", "same.bin", "crlf_to_lf.txt")
    for code in (1, 0):
        broken = subprocess.CompletedProcess(["git"], code, _DST_SENTINEL.encode(), _DST_SENTINEL.encode())

        def faulty(args: Sequence[str], *, reply=broken, **options: Any) -> subprocess.CompletedProcess[bytes]:
            return reply if args[0] == "cat-file" else real_git(args, **options)

        with patch.object(sys.modules[__name__], "run_git", faulty):
            status, out, err = _dst_cli(seen, "--repo", str(repo), "--file", rng.choice(names), "--json")
        assert status == 2 and not out and "error:" in err


def _dst_run(root: Path) -> None:
    seen: list[str] = []
    repo = root / "repo"
    expected, head = _dst_fixture(repo)
    before = _dst_state(repo)
    names = sorted(expected)
    report = build_report(repo, [*reversed(names), "same.txt"])
    assert report == build_report(repo, names) and report["ok"] is False
    assert report["head"] == head
    assert [(row["path"], row["status"]) for row in report["files"]] == sorted(expected.items())
    assert set(expected.values()) == {
        "identical", "eol_only", "content_changed", "missing", "not_regular", "not_committed", "too_large",
    }
    twice = build_report(repo, ["same.txt", "same.txt"])
    assert twice["ok"] is True and [row["path"] for row in twice["files"]] == ["same.txt"]
    assert build_report(repo, ["same.bin", "same.txt"])["ok"] is True
    only = build_report(repo, ["lf_to_crlf.txt"])
    assert only["ok"] is False and [row["status"] for row in only["files"]] == ["eol_only"]
    _dst_cli_checks(root, repo, seen)
    _dst_failures(root, repo, seen)
    _dst_faults(repo, seen)
    assert _dst_state(repo) == before
    seen.append(json.dumps(report))
    assert all(_DST_SENTINEL not in text for text in seen)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        _dst_run(Path(temporary))


if __name__ == "__main__":
    raise SystemExit(main())
