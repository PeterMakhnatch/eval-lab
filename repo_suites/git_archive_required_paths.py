from __future__ import annotations

import argparse
import itertools
import json
import resource
import subprocess
import tarfile
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import TypedDict

from . import rt_common
from .rt_common import canon
from .submodule_checkout_check import GIT_TIMEOUT, _bounded_output, _git_environment

MAX_TREE_ENTRIES = 200_000
MAX_MEMBERS = 200_000
MAX_REQUIRED = 4_096
MAX_PATH_BYTES = 4_096
MAX_PATHS_FILE_BYTES = 1 << 20
MAX_ARCHIVE_BYTES = 4 << 30
MAX_TIMEOUT = 3_600.0
DEFAULT_TIMEOUT = 120.0
TAR_BLOCK = 512
STATUSES = ("archived", "export_ignored", "missing_at_commit", "archive_only")


class Row(TypedDict):
    path: str
    status: str
    in_tree: bool
    in_archive: bool


class Report(TypedDict):
    ok: bool
    commit: str
    worktree_attributes: bool
    tree_entries: int
    archive_members: int
    counts: dict[str, int]
    paths: list[Row]
    message: str


def _limit_archive_size() -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_ARCHIVE_BYTES, MAX_ARCHIVE_BYTES))


def _git(repo: Path, *args: str, timeout: float = GIT_TIMEOUT, limit_file: bool = False) -> bytes:
    assert repo.is_absolute() and args and 0 < timeout <= MAX_TIMEOUT
    env = _git_environment()
    env.update(GIT_CEILING_DIRECTORIES=str(repo.parent), GIT_NO_REPLACE_OBJECTS="1", GIT_ATTR_NOSYSTEM="1")
    with subprocess.Popen(
        [*rt_common.GIT, *args], cwd=repo, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        preexec_fn=_limit_archive_size if limit_file else None,
    ) as process:
        code, stdout, stderr = _bounded_output(process, timeout)
    if code != 0:
        detail = stderr[-400:].decode("utf-8", "replace").strip()
        raise ValueError(f"git {args[0]} failed with exit {code}: {detail}")
    return stdout


def _resolve_commit(repo: Path, rev: str) -> str:
    if not rev or "\0" in rev or len(rev) > MAX_PATH_BYTES:
        raise ValueError(f"invalid commit revision: {rev!r}")
    raw = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}")
    commit = raw.decode("ascii", "replace").strip()
    if len(commit) not in (40, 64) or commit.strip("0123456789abcdef"):
        raise ValueError(f"unexpected commit id for {rev!r}: {raw[:128]!r}")
    return commit


def _tree_names(repo: Path, commit: str) -> list[str]:
    raw = _git(repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", commit)
    if raw and not raw.endswith(b"\0"):
        raise ValueError("git ls-tree output is not NUL-terminated")
    names = raw.split(b"\0")[:-1] if raw else []
    if len(names) > MAX_TREE_ENTRIES:
        raise ValueError(f"commit tree exceeds {MAX_TREE_ENTRIES} entries")
    if not all(names):
        raise ValueError("git ls-tree output has an empty path")
    return [name.decode("utf-8", "surrogateescape") for name in names]


def _member_name(raw: str) -> str:
    name = raw.rstrip("/")
    parts = name.split("/")
    if not name or name.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe archive member: {raw!r}")
    return name


def _check_tar_end(archive: Path) -> None:
    size = archive.stat().st_size
    if size < 2 * TAR_BLOCK or size % TAR_BLOCK:
        raise ValueError(f"git archive is truncated at {size} bytes")
    with archive.open("rb") as handle:
        handle.seek(size - 2 * TAR_BLOCK)
        trailer = handle.read(2 * TAR_BLOCK)
    if len(trailer) != 2 * TAR_BLOCK or trailer.strip(b"\0"):
        raise ValueError("git archive lacks an end-of-archive marker")


def _tar_members(archive: Path) -> list[str]:
    names: list[str] = []
    try:
        with tarfile.open(archive, mode="r:", encoding="utf-8", errors="surrogateescape") as tar:
            for _ in range(MAX_MEMBERS + 1):
                info = tar.next()
                if info is None:
                    return names
                names.append(_member_name(info.name))
            raise ValueError(f"git archive exceeds {MAX_MEMBERS} members")
    except tarfile.TarError as exc:
        raise ValueError(f"cannot read git archive: {exc}") from exc


def _archive_names(repo: Path, commit: str, worktree_attributes: bool, timeout: float) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="git-archive-required-") as raw:
        archive = Path(raw).resolve() / "export.tar"
        flags = ["--worktree-attributes"] if worktree_attributes else []
        _git(repo, "archive", "--format=tar", f"--output={archive}", *flags, commit, timeout=timeout, limit_file=True)
        _check_tar_end(archive)
        return _tar_members(archive)


def _with_ancestors(names: Sequence[str]) -> set[str]:
    result: set[str] = set()
    for name in names:
        assert name and not name.startswith("/")
        result.add(name)
        cut = name.rfind("/")
        for _ in range(len(name)):
            if cut <= 0 or name[:cut] in result:
                break
            result.add(name[:cut])
            cut = name.rfind("/", 0, cut)
    return result


def _normalize_required(raw: str) -> str:
    text = raw[:-1] if raw.endswith("/") else raw
    parts = text.split("/")
    invalid = not text or text.startswith("/") or any(part in ("", ".", "..") for part in parts)
    if invalid or "\0" in text or "\n" in text or len(text.encode("utf-8")) > MAX_PATH_BYTES:
        raise ValueError(f"invalid required path: {raw!r}")
    return text


def _read_paths_file(path: Path) -> list[str]:
    with path.open("rb") as handle:
        data = handle.read(MAX_PATHS_FILE_BYTES + 1)
    if len(data) > MAX_PATHS_FILE_BYTES:
        raise ValueError(f"paths file exceeds {MAX_PATHS_FILE_BYTES} bytes: {path}")
    return [line for line in data.decode("utf-8").splitlines() if line]


def _required_paths(paths: Sequence[str], paths_file: Path | None) -> list[str]:
    raw = list(paths)
    if paths_file is not None:
        raw.extend(_read_paths_file(paths_file))
    if not raw:
        raise ValueError("no required paths: pass --path or --paths-file")
    if len(raw) > MAX_REQUIRED:
        raise ValueError(f"more than {MAX_REQUIRED} required paths")
    return list(dict.fromkeys(_normalize_required(item) for item in raw))


def _classify(path: str, tree: set[str], archive: set[str]) -> Row:
    in_tree, in_archive = path in tree, path in archive
    if in_archive:
        status = "archived" if in_tree else "archive_only"
    else:
        status = "export_ignored" if in_tree else "missing_at_commit"
    return {"path": path, "status": status, "in_tree": in_tree, "in_archive": in_archive}


def build_report(
    repo: Path, rev: str, required: Sequence[str], *, worktree_attributes: bool, timeout: float
) -> Report:
    assert isinstance(repo, Path) and required and 0 < timeout <= MAX_TIMEOUT
    repo = repo.resolve(strict=True)
    if not repo.is_dir():
        raise ValueError(f"not a repository directory: {repo}")
    commit = _resolve_commit(repo, rev)
    tree_names = _tree_names(repo, commit)
    archive_names = _archive_names(repo, commit, worktree_attributes, timeout)
    tree, archive = _with_ancestors(tree_names), _with_ancestors(archive_names)
    rows = [_classify(path, tree, archive) for path in required]
    counts = {status: sum(row["status"] == status for row in rows) for status in STATUSES}
    assert sum(counts.values()) == len(rows) == len(required)
    summary = " ".join(f"{status}={counts[status]}" for status in STATUSES)
    return {
        "ok": counts["archived"] == len(rows),
        "commit": commit,
        "worktree_attributes": worktree_attributes,
        "tree_entries": len(tree_names),
        "archive_members": len(archive_names),
        "counts": counts,
        "paths": rows,
        "message": f"git archive of {commit[:12]}: {len(rows)} required path(s): {summary}",
    }


def _render_text(report: Report) -> str:
    lines = [report["message"]]
    lines.extend(f"{row['status']:<17} {ascii(row['path'])}" for row in report["paths"])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.git_archive_required_paths",
        description=(
            "Compare required paths with the member list of the real git archive of a commit. "
            "A path in the commit tree but not in the archive is export_ignored; "
            "a path absent from the commit tree is missing_at_commit."
        ),
        epilog="Exit: 0 report emitted, 1 a required path is not archived with --strict, 2 usage or git error.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="worktree root or bare repository")
    parser.add_argument("--commit", default="HEAD", help="commit-ish to archive (default: HEAD)")
    parser.add_argument("--path", dest="paths", action="append", default=[], metavar="PATH", help="required path, repeatable")
    parser.add_argument("--paths-file", type=Path, help="file with 1 required path per line")
    parser.add_argument("--worktree-attributes", action="store_true", help="pass --worktree-attributes to git archive")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="git archive timeout in seconds")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any required path is not archived")
    parser.add_argument("--out", type=Path, help="write report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 0 < args.timeout <= MAX_TIMEOUT:
        parser.error(f"--timeout must be in (0, {MAX_TIMEOUT:g}]")
    try:
        required = _required_paths(args.paths, args.paths_file)
        report = build_report(
            args.repo, args.commit, required,
            worktree_attributes=args.worktree_attributes, timeout=args.timeout,
        )
        rendered = canon(report) if args.json else _render_text(report)
        if args.out is None:
            print(rendered, flush=True)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


DST_REQUIRED = (
    "keep.txt", "old.txt", "local.txt", "secret.cfg", "docs", "docs/guide.md", "src/", "src/gen.py", "absent.txt",
)
DST_EXPECTED = {
    "keep.txt": "archived", "old.txt": "missing_at_commit", "local.txt": "export_ignored",
    "secret.cfg": "export_ignored", "docs": "export_ignored", "docs/guide.md": "export_ignored",
    "src": "archived", "src/gen.py": "export_ignored", "absent.txt": "missing_at_commit",
}
DST_ATTRIBUTES = "secret.cfg export-ignore\ndocs export-ignore\nsrc/gen.py export-ignore\n"


def _dst_cli(*argv: str) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_git(cwd: Path, *args: str) -> str:
    env = _git_environment()
    env.update(
        GIT_ALLOW_PROTOCOL="file", GIT_CEILING_DIRECTORIES=str(cwd.parent),
        GIT_AUTHOR_NAME=rt_common.SEED_NAME, GIT_AUTHOR_EMAIL=rt_common.SEED_EMAIL,
        GIT_COMMITTER_NAME=rt_common.SEED_NAME, GIT_COMMITTER_EMAIL=rt_common.SEED_EMAIL,
        GIT_AUTHOR_DATE=rt_common.SEED_DATE, GIT_COMMITTER_DATE=rt_common.SEED_DATE,
    )
    done = subprocess.run(
        [*rt_common.GIT, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, timeout=10.0, check=False,
    )
    assert done.returncode == 0, (args, done.stderr[-400:])
    return done.stdout.decode("utf-8").strip()


def _dst_repository(root: Path) -> tuple[Path, str, str]:
    repo = root / "work tree"
    for relative in ("keep.txt", "old.txt", "local.txt", "secret.cfg", "docs/guide.md", "src/app.py", "src/gen.py"):
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text(f"{relative}\n", encoding="utf-8")
    (repo / ".gitattributes").write_text(DST_ATTRIBUTES, encoding="utf-8")
    _dst_git(repo, "init", "-q", "--template=", "-b", "main")
    (repo / ".git/info").mkdir()
    (repo / ".git/info/attributes").write_text("local.txt export-ignore\n", encoding="utf-8")
    _dst_git(repo, "add", "-A")
    _dst_git(repo, "commit", "-q", "-m", "seed")
    first = _dst_git(repo, "rev-parse", "HEAD")
    _dst_git(repo, "rm", "-q", "old.txt")
    _dst_git(repo, "commit", "-q", "-m", "drop old")
    second = _dst_git(repo, "rev-parse", "HEAD")
    assert first != second and len(second) in (40, 64)
    return repo, first, second


def _dst_statuses(repo: Path, rev: str, worktree_attributes: bool = False) -> dict[str, str]:
    required = _required_paths(DST_REQUIRED, None)
    report = build_report(repo, rev, required, worktree_attributes=worktree_attributes, timeout=30.0)
    assert report["ok"] is (report["counts"]["archived"] == len(required))
    assert [row["path"] for row in report["paths"]] == required
    return {row["path"]: row["status"] for row in report["paths"]}


def _dst_happy(root: Path, repo: Path, first: str, second: str) -> None:
    required = _required_paths(DST_REQUIRED, None)
    report = build_report(repo, "HEAD", required, worktree_attributes=False, timeout=30.0)
    assert report["commit"] == second and report["ok"] is False
    assert report["tree_entries"] == 7 and report["archive_members"] == 4
    assert report["counts"] == {"archived": 2, "export_ignored": 5, "missing_at_commit": 2, "archive_only": 0}
    assert _dst_statuses(repo, "HEAD") == DST_EXPECTED
    assert _dst_statuses(repo, first) == {**DST_EXPECTED, "old.txt": "archived"}
    bare = root / "mirror.git"
    _dst_git(root, "clone", "-q", "--bare", "--no-local", str(repo), str(bare))
    assert _dst_statuses(bare, "HEAD") == {**DST_EXPECTED, "local.txt": "archived"}
    attributes = repo / ".gitattributes"
    attributes.write_text(DST_ATTRIBUTES + "keep.txt export-ignore\n", encoding="utf-8")
    assert _dst_statuses(repo, "HEAD") == DST_EXPECTED
    assert _dst_statuses(repo, "HEAD", True) == {**DST_EXPECTED, "keep.txt": "export_ignored"}
    attributes.write_text(DST_ATTRIBUTES, encoding="utf-8")


def _dst_flags(root: Path, repo: Path, first: str) -> None:
    code, help_text, err = _dst_cli("--help")
    assert code == 0 and not err
    assert all(flag in help_text for flag in ("--repo", "--commit", "--path", "--json", "--strict", "--out"))
    base = ("--repo", str(repo))
    code, text, err = _dst_cli(*base, "--json", "--path", "keep.txt", "--path", "docs/")
    report = json.loads(text)
    assert code == 0 and not err and text == canon(report) + "\n"
    assert [row["status"] for row in report["paths"]] == ["archived", "export_ignored"]
    out = root / "nested" / "report.json"
    strict = (*base, "--strict", "--json", "--path", "keep.txt", "--path", "docs/")
    assert _dst_cli(*strict, "--out", str(out)) == (1, "", "")
    assert out.read_text(encoding="utf-8") == text
    listing = root / "required.txt"
    listing.write_text("keep.txt\n\nsrc/app.py\nkeep.txt\n", encoding="utf-8")
    code, text, err = _dst_cli(*base, "--strict", "--json", "--paths-file", str(listing))
    assert code == 0 and not err and json.loads(text)["counts"]["archived"] == 2
    assert _dst_cli(*base, "--strict", "--commit", first, "--path", "old.txt")[0] == 0
    code, text, err = _dst_cli(*base, "--strict", "--path", "secret.cfg", "--path", "absent.txt")
    assert code == 1 and not err and "export_ignored    'secret.cfg'" in text
    assert "missing_at_commit 'absent.txt'" in text
    plain = root / "plain"
    plain.mkdir()
    for argv in (
        (*base,), (*base, "--path", "../x"), (*base, "--path", "/abs"), (*base, "--path", "a//b"),
        (*base, "--path", "keep.txt", "--commit", "no-such-rev"), (*base, "--path", "keep.txt", "--timeout", "0"),
        ("--repo", str(plain), "--path", "keep.txt"), (*base, "--path", "keep.txt", "--out", str(plain)),
        (*base, "--paths-file", str(root / "missing.txt")),
    ):
        code, text, err = _dst_cli(*argv)
        assert code == 2 and not text and "error:" in err, argv


def _dst_fault(repo: Path, tamper: str) -> tuple[int, str, str]:
    from unittest.mock import patch

    real = _git

    def faulty(cwd: Path, *args: str, timeout: float = GIT_TIMEOUT, limit_file: bool = False) -> bytes:
        raw = real(cwd, *args, timeout=timeout, limit_file=limit_file)
        if args[0] == "ls-tree" and tamper == "unterminated":
            return raw[:-1]
        if args[0] == "ls-tree" and tamper == "drop-keep":
            return raw.replace(b"keep.txt\0", b"")
        output = Path(args[2].removeprefix("--output=")) if args[0] == "archive" else None
        if output is not None and tamper == "garbage":
            output.write_bytes(b"\x7f" * TAR_BLOCK * 2 + b"\0" * TAR_BLOCK * 2)
        if output is not None and tamper == "truncate":
            with output.open("r+b") as handle:
                handle.truncate(3 * TAR_BLOCK)
        return raw

    with patch(f"{__name__}._git", faulty):
        return _dst_cli("--repo", str(repo), "--strict", "--json", "--path", "keep.txt")


def _dst_faults(repo: Path) -> None:
    from unittest.mock import patch

    for tamper in ("unterminated", "garbage", "truncate"):
        code, text, err = _dst_fault(repo, tamper)
        assert code == 2 and not text and "error:" in err, tamper
    code, text, err = _dst_fault(repo, "drop-keep")
    assert code == 1 and not err and json.loads(text)["paths"][0]["status"] == "archive_only"
    assert _dst_fault(repo, "none")[0] == 0
    for name in ("MAX_MEMBERS", "MAX_TREE_ENTRIES"):
        with patch(f"{__name__}.{name}", 2):
            code, text, err = _dst_cli("--repo", str(repo), "--path", "keep.txt")
        assert code == 2 and "exceeds 2" in err, name
    with patch(f"{__name__}.MAX_ARCHIVE_BYTES", 4 * TAR_BLOCK):
        code, text, err = _dst_cli("--repo", str(repo), "--path", "keep.txt")
    assert code == 2 and "git archive failed" in err
    clock = itertools.count(0.0, 1_000.0)
    with patch("time.monotonic", side_effect=lambda: next(clock)):
        code, text, err = _dst_cli("--repo", str(repo), "--path", "keep.txt")
    assert code == 2 and "timed out" in err


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="archive-required-dst-", dir=root) as raw:
        scratch = Path(raw).resolve()
        repo, first, second = _dst_repository(scratch)
        _dst_happy(scratch, repo, first, second)
        _dst_flags(scratch, repo, first)
        _dst_faults(repo)


if __name__ == "__main__":
    raise SystemExit(main())
