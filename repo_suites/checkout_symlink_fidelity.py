from __future__ import annotations

import argparse
import errno
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, normalize_claim, run_git

SCHEMA = 1
MAX_LINKS = 2048
MAX_PATHS = 512
MAX_TREE_BYTES = 16 << 20
MAX_TREE_ENTRIES = 100_000
MAX_TARGET_BYTES = 64 << 10
GIT_TIMEOUT = 30.0
_OID_RE = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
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


def _git(
    root: Path, env: Mapping[str, str], *args: str, limit: int = MAX_TREE_BYTES
) -> bytes:
    assert args and limit > 0
    try:
        proc = run_git(args, cwd=root, env=env, timeout=GIT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out") from None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise RuntimeError(f"could not run git {args[0]}") from None
    if proc.returncode:
        raise RuntimeError(f"git {args[0]} failed ({proc.returncode})")
    if len(proc.stdout) > limit:
        raise RuntimeError(f"git {args[0]} output exceeds {limit} bytes")
    return proc.stdout


def _snapshot(repo: Path, env: Mapping[str, str]) -> tuple[Path, str]:
    top = _git(repo, env, "rev-parse", "--show-toplevel", limit=MAX_TARGET_BYTES)
    if top.count(b"\n") != 1 or not top.endswith(b"\n") or b"\0" in top:
        raise RuntimeError("could not resolve the repository root")
    root = Path(os.fsdecode(top[:-1]))
    if not root.is_absolute():
        raise RuntimeError("could not resolve the repository root")
    raw_head = _git(
        root, env, "rev-parse", "--verify", "HEAD^{commit}", limit=MAX_TARGET_BYTES
    ).strip()
    if not _OID_RE.fullmatch(raw_head):
        raise RuntimeError("could not resolve an immutable HEAD commit")
    return root, raw_head.decode("ascii")


def _display(raw: bytes) -> str:
    return raw.decode("utf-8", "backslashreplace")


def _tracked_links(root: Path, env: Mapping[str, str], head: str) -> dict[bytes, str]:
    raw = _git(root, env, "ls-tree", "-rz", "--full-tree", head, "--")
    records = raw.split(b"\0")
    if len(records) > MAX_TREE_ENTRIES + 1:
        raise RuntimeError(f"Git tree exceeds {MAX_TREE_ENTRIES} entries")
    links: dict[bytes, str] = {}
    for record in records:
        if not record:
            continue
        metadata, separator, path = record.partition(b"\t")
        fields = metadata.split()
        if not separator or not path or len(fields) != 3:
            raise RuntimeError("unexpected git ls-tree output")
        mode, kind, oid = fields
        if mode != b"120000":
            continue
        if kind != b"blob" or not _OID_RE.fullmatch(oid):
            raise RuntimeError("unexpected Git symlink object")
        if path in links:
            raise RuntimeError("duplicate Git symlink path")
        links[path] = oid.decode("ascii")
        if len(links) > MAX_LINKS:
            raise RuntimeError(f"tracked symlinks exceed {MAX_LINKS}")
    return links


def _normalize_paths(paths: Sequence[str] | None) -> list[bytes] | None:
    if paths is None:
        return None
    if isinstance(paths, (str, bytes)) or not 0 < len(paths) <= MAX_PATHS:
        raise ValueError(f"expected 1 to {MAX_PATHS} paths")
    selected = set()
    for raw in paths:
        path = normalize_claim(raw)
        if path is None or path.endswith("/") or any(
            part.casefold() == ".git" for part in path.split("/")
        ):
            raise ValueError("expected a repository-relative file path")
        selected.add(os.fsencode(path))
    return sorted(selected)


def _read_link(root_fd: int, path: bytes) -> tuple[str, bytes | None]:
    parts = path.split(b"/")
    try:
        with ExitStack() as stack:
            parent = root_fd
            for part in parts[:-1]:
                parent = os.open(part, _DIRECTORY_FLAGS, dir_fd=parent)
                stack.callback(os.close, parent)
            actual = os.readlink(parts[-1], dir_fd=parent)
    except FileNotFoundError:
        return "missing", None
    except OSError as exc:
        if exc.errno in (errno.EINVAL, errno.ELOOP, errno.ENOTDIR):
            return "not_symlink", None
        raise RuntimeError("could not inspect checkout symlink") from None
    assert isinstance(actual, bytes) and len(actual) <= MAX_TARGET_BYTES
    return "read", actual


def _inspect(
    root: Path, root_fd: int, env: Mapping[str, str], path: bytes, oid: str
) -> dict[str, Any]:
    expected = _git(root, env, "cat-file", "blob", oid, limit=MAX_TARGET_BYTES + 1)
    if len(expected) > MAX_TARGET_BYTES:
        raise RuntimeError(f"Git symlink target exceeds {MAX_TARGET_BYTES} bytes")
    state, actual = _read_link(root_fd, path)
    if state == "missing":
        status = state
    elif state == "not_symlink":
        status = state
    elif actual == expected:
        status = "ok"
    else:
        status = "target_mismatch"
    return {
        "path": _display(path),
        "status": status,
        "expected_target": _display(expected),
        "actual_target": _display(actual) if actual is not None else None,
    }


def build_report(repo: Path, paths: Sequence[str] | None = None) -> dict[str, Any]:
    if not isinstance(repo, Path):
        raise ValueError("repository must be a path")
    selected = _normalize_paths(paths)
    env = _environment()
    root, head = _snapshot(repo, env)
    tracked = _tracked_links(root, env, head)
    try:
        root_fd = os.open(root, _DIRECTORY_FLAGS)
    except OSError:
        raise RuntimeError("could not open repository root") from None
    try:
        candidates = sorted(tracked) if selected is None else selected
        assert len(candidates) <= max(MAX_LINKS, MAX_PATHS)
        rows = []
        for path in candidates:
            oid = tracked.get(path)
            if oid is None:
                rows.append({
                    "path": _display(path), "status": "not_tracked_symlink",
                    "expected_target": None, "actual_target": None,
                })
            else:
                rows.append(_inspect(root, root_fd, env, path, oid))
    finally:
        os.close(root_fd)
    findings = sum(row["status"] != "ok" for row in rows)
    return {
        "schema": SCHEMA,
        "repo": str(root),
        "head": head,
        "ok": findings == 0,
        "links_checked": len(rows),
        "findings_count": findings,
        "links": rows,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.checkout_symlink_fidelity",
        description="Compare committed Git symlink targets with checkout readlink results.",
        epilog="Matching dangling symlinks pass because targets are never resolved.",
    )
    parser.add_argument(
        "--repo", type=Path, default=Path("."),
        help="worktree or directory inside it (default: current directory)",
    )
    parser.add_argument(
        "--path", action="append",
        help=f"literal repository-relative path; repeat for up to {MAX_PATHS} selections",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when findings exist")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _text_report(report: Mapping[str, Any]) -> str:
    lines = [
        f"HEAD {report['head']} ({report['links_checked']} selected, "
        f"{report['findings_count']} findings)"
    ]
    for row in report["links"]:
        actual = row["actual_target"] if row["actual_target"] is not None else "-"
        expected = row["expected_target"] if row["expected_target"] is not None else "-"
        lines.append(f"{row['status']}\t{row['path']}\t{expected}\t{actual}")
    return "\n".join(lines)


def _write_report(out: Path, report: Mapping[str, Any], payload: str) -> None:
    target = out.parent.resolve() / out.name
    if ".git" in target.parts or target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("--out must name a regular report file outside Git metadata")
    root = Path(str(report["repo"]))
    for row in report["links"]:
        selected = root / str(row["path"])
        if target.is_relative_to(selected) or selected.is_relative_to(target):
            raise ValueError("--out conflicts with a selected path")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        staged = Path(temporary) / "report"
        staged.write_text(payload, encoding="utf-8", newline="\n")
        staged.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, args.path)
        payload = (canon(report) if args.json else _text_report(report)) + "\n"
        if args.out is not None:
            _write_report(args.out, report, payload)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(payload)
    return int(args.strict and not report["ok"])


def _capture(action: Any) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_fixture(repo: Path) -> str:
    repo.mkdir()
    env = _environment()
    run_git(["init", "-q", "-b", "main"], cwd=repo, env=env)
    for name in ("target.txt", "other.txt", "plain.txt"):
        (repo / name).write_text(name + "\n", encoding="utf-8")
    links = {
        "good": "target.txt",
        "dangling": "absent/target",
        "nested/link": "../target.txt",
        "wrong": "target.txt",
        "text": "target.txt",
        "missing": "target.txt",
    }
    for name, target in links.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
    run_git(["add", "-A", "-f", "."], cwd=repo, env=env)
    run_git(["commit", "-q", "-m", "dst"], cwd=repo, env=env)
    head = run_git(["rev-parse", "HEAD"], cwd=repo, env=env).stdout.decode("ascii").strip()
    (repo / "wrong").unlink()
    (repo / "wrong").symlink_to("other.txt")
    (repo / "text").unlink()
    (repo / "text").write_text("target.txt", encoding="utf-8")
    (repo / "missing").unlink()
    return head


def _dst_reports(repo: Path, head: str) -> dict[str, Any]:
    report = build_report(repo)
    assert report["head"] == head and report["schema"] == SCHEMA
    assert report["links_checked"] == 6 and report["findings_count"] == 3
    assert not report["ok"] and canon(report) == canon(build_report(repo))
    rows = {row["path"]: row for row in report["links"]}
    assert [rows[name]["status"] for name in ("good", "dangling", "nested/link")] == ["ok"] * 3
    assert rows["text"]["status"] == "not_symlink"
    assert rows["wrong"]["status"] == "target_mismatch"
    assert rows["missing"]["status"] == "missing"
    assert rows["wrong"]["expected_target"] == "target.txt"
    assert rows["wrong"]["actual_target"] == "other.txt"
    assert (repo / "dangling").is_symlink() and not (repo / "dangling").exists()
    selected = build_report(repo, ["plain.txt", "dangling", "good", "good"])
    assert [row["path"] for row in selected["links"]] == ["dangling", "good", "plain.txt"]
    assert selected["findings_count"] == 1
    assert selected["links"][-1]["status"] == "not_tracked_symlink"
    return report


def _dst_cli(root: Path, repo: Path, report: Mapping[str, Any]) -> None:
    base = ["--repo", str(repo)]
    code, output, errors = _capture(lambda: main([*base, "--json"]))
    assert (code, errors) == (0, "") and output == canon(report) + "\n"
    code, strict_output, errors = _capture(
        lambda: main([*base, "--path", "text", "--json", "--strict"])
    )
    assert code == 1 and errors == "" and json.loads(strict_output)["findings_count"] == 1
    sink = root / "nested" / "report.json"
    code, output, errors = _capture(
        lambda: main([*base, "--path", "dangling", "--json", "--strict", "--out", str(sink)])
    )
    assert (code, errors) == (0, "") and output == sink.read_text(encoding="utf-8")
    assert json.loads(output)["ok"] is True
    code, text, errors = _capture(lambda: main([*base, "--path", "text"]))
    assert (code, errors) == (0, "") and "not_symlink\ttext" in text
    code, output, errors = _capture(lambda: main(["--help"]))
    assert (code, errors) == (0, "")
    assert all(flag in output for flag in ("--repo", "--path", "--json", "--strict", "--out"))
    code, output, errors = _capture(lambda: main([*base, "--path", "../escape"]))
    assert code == 2 and output == "" and "error:" in errors


def _dst_fault(repo: Path) -> None:
    real_git = run_git

    def faulty(args: Sequence[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "cat-file":
            return subprocess.CompletedProcess(["git"], 1, b"", b"injected")
        return real_git(args, **options)

    with patch.object(sys.modules[__name__], "run_git", faulty):
        code, output, errors = _capture(
            lambda: main(["--repo", str(repo), "--path", "good", "--json"])
        )
    assert code == 2 and output == "" and "git cat-file failed (1)" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-symlink-dst-", dir=root) as temporary:
        workspace = Path(temporary)
        repo = workspace / "repo"
        head = _dst_fixture(repo)
        report = _dst_reports(repo, head)
        _dst_cli(workspace, repo, report)
        _dst_fault(repo)
    args = build_parser().parse_args(())
    assert args.repo == Path(".") and args.path is None and args.out is None
    assert not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
