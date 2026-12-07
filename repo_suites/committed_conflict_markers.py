from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, normalize_claim, run_git, seed_commit

SCHEMA = 1
DEFAULT_WIDTH = 7
MAX_WIDTH = 64
MAX_PATHS = 4096
MAX_BLOCKS = 4096
MAX_LINES = 1_000_000
MAX_BLOB_BYTES = 16 << 20
DEFAULT_TIMEOUT = 10.0
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_Block = tuple[int, int, bytes]


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a number in (0, 60]") from exc
    if not 0 < value <= 60:
        raise argparse.ArgumentTypeError("timeout must be a number in (0, 60]")
    return value


def _override(raw: str) -> tuple[str, int]:
    path, separator, value = raw.rpartition("=")
    normalized = normalize_claim(path)
    if not separator or normalized is None or normalized.endswith("/"):
        raise argparse.ArgumentTypeError("expected PATH=WIDTH with a repository-relative file path")
    try:
        width = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"marker width must be in 1..{MAX_WIDTH}") from exc
    if not 1 <= width <= MAX_WIDTH:
        raise argparse.ArgumentTypeError(f"marker width must be in 1..{MAX_WIDTH}")
    return normalized, width


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.committed_conflict_markers",
        description="Report complete conflict-marker blocks introduced between two commits.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="repository or a directory inside it")
    parser.add_argument("--base", required=True, help="base commit")
    parser.add_argument("--submission", required=True, help="submission commit")
    parser.add_argument("--path", action="append", default=[], help="limit the comparison to this repository-relative path")
    parser.add_argument(
        "--marker-width", action="append", type=_override, default=[], metavar="PATH=WIDTH",
        help=f"override conflict-marker-size for a path; width is 1..{MAX_WIDTH}",
    )
    parser.add_argument("--timeout", type=_timeout, default=DEFAULT_TIMEOUT, metavar="SECONDS")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when introduced blocks are found")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _environment() -> dict[str, str]:
    env = git_env(SEED_NAME, SEED_EMAIL)
    env.update(
        GIT_ALLOW_PROTOCOL="", GIT_LITERAL_PATHSPECS="1", GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0",
    )
    return env


def _git(
    root: Path, env: Mapping[str, str], args: Sequence[str], timeout: float,
    *, data: bytes | None = None, accept: tuple[int, ...] = (0,),
) -> subprocess.CompletedProcess[bytes]:
    assert args and 0 < timeout <= 60
    proc = run_git(args, cwd=root, env=env, data=data, timeout=timeout, check=False)
    if proc.returncode not in accept:
        detail = proc.stderr[-400:].decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {args[0]} failed ({proc.returncode}): {detail}")
    return proc


def _commit(root: Path, env: Mapping[str, str], ref: str, timeout: float) -> str:
    proc = _git(root, env, ("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"), timeout)
    value = proc.stdout.decode("ascii").strip()
    if not _OID.fullmatch(value):
        raise RuntimeError("git rev-parse returned an invalid commit id")
    return value


def _open_repo(repo: Path, base: str, submission: str, timeout: float) -> tuple[Path, dict[str, str], str, str]:
    if not isinstance(repo, Path) or not repo.is_dir():
        raise ValueError("repository must be an existing directory")
    env = _environment()
    proc = _git(repo, env, ("rev-parse", "--show-toplevel"), timeout)
    raw = proc.stdout.removesuffix(b"\n")
    if not raw or b"\0" in raw or not os.path.isabs(raw):
        raise RuntimeError("could not resolve a Git worktree")
    root = Path(os.fsdecode(raw))
    return root, env, _commit(root, env, base, timeout), _commit(root, env, submission, timeout)


def _paths(raw: Sequence[str]) -> list[str]:
    if isinstance(raw, (str, bytes)) or len(raw) > MAX_PATHS:
        raise ValueError(f"expected at most {MAX_PATHS} paths")
    selected: set[str] = set()
    for value in raw:
        path = normalize_claim(value)
        if path is None or path.endswith("/") or any(part.casefold() == ".git" for part in path.split("/")):
            raise ValueError(f"unsafe repository-relative path: {value!r}")
        selected.add(path)
    return sorted(selected)


def _overrides(raw: Sequence[tuple[str, int]]) -> dict[str, int]:
    if isinstance(raw, (str, bytes)) or len(raw) > MAX_PATHS:
        raise ValueError(f"expected at most {MAX_PATHS} marker-width overrides")
    result: dict[str, int] = {}
    for path, width in raw:
        normalized = normalize_claim(path)
        if normalized is None or normalized.endswith("/") or not 1 <= width <= MAX_WIDTH:
            raise ValueError(f"invalid marker-width override: {path!r}={width!r}")
        if normalized in result and result[normalized] != width:
            raise ValueError(f"conflicting marker widths for {normalized}")
        result[normalized] = width
    return result


def _changed_paths(
    root: Path, env: Mapping[str, str], base: str, submission: str,
    selected: Sequence[str], timeout: float,
) -> list[str]:
    args = ["diff", "--name-only", "-z", "--no-renames", base, submission, "--", *selected]
    raw = _git(root, env, args, timeout).stdout
    fields = raw.split(b"\0")
    if fields.pop() or len(fields) > MAX_PATHS:
        raise RuntimeError("unexpected or excessive git diff output")
    try:
        paths = [field.decode("utf-8") for field in fields]
    except UnicodeDecodeError as exc:
        raise ValueError("changed paths must be valid UTF-8") from exc
    if len(set(paths)) != len(paths) or any(normalize_claim(path) != path for path in paths):
        raise RuntimeError("unexpected path in git diff output")
    return paths


def _widths(
    root: Path, env: Mapping[str, str], commit: str, paths: Sequence[str],
    overrides: Mapping[str, int], timeout: float, index: Path,
) -> dict[str, int]:
    assert len(paths) <= MAX_PATHS
    attr_env = {**env, "GIT_INDEX_FILE": str(index)}
    _git(root, attr_env, ("read-tree", commit), timeout)
    data = b"".join(os.fsencode(path) + b"\0" for path in paths)
    proc = _git(root, attr_env, ("check-attr", "--cached", "-z", "conflict-marker-size", "--stdin"), timeout, data=data)
    fields = proc.stdout.split(b"\0")
    if fields.pop() or len(fields) != 3 * len(paths):
        raise RuntimeError("unexpected git check-attr output")
    widths = dict(overrides)
    for offset in range(0, len(fields), 3):
        path = os.fsdecode(fields[offset])
        attribute, value = fields[offset + 1], fields[offset + 2]
        if path not in paths or attribute != b"conflict-marker-size" or path in overrides:
            continue
        if value == b"unspecified":
            continue
        if not value.isdigit() or not 1 <= int(value) <= MAX_WIDTH:
            raise ValueError(f"invalid committed conflict-marker-size for {path}: {os.fsdecode(value)!r}")
        widths[path] = int(value)
    return {path: widths.get(path, DEFAULT_WIDTH) for path in paths}


def _blob(
    root: Path, env: Mapping[str, str], commit: str, path: str, timeout: float
) -> bytes | None:
    proc = _git(root, env, ("show", f"{commit}:{path}"), timeout, accept=(0, 128))
    if proc.returncode == 128:
        missing = b"does not exist" in proc.stderr or b"exists on disk, but not in" in proc.stderr
        if not missing:
            detail = proc.stderr[-400:].decode("utf-8", "replace").strip()
            raise RuntimeError(f"git show failed (128): {detail}")
        return None
    if len(proc.stdout) > MAX_BLOB_BYTES:
        raise ValueError(f"committed blob exceeds {MAX_BLOB_BYTES} bytes: {path}")
    return proc.stdout


def _is_marker(line: bytes, char: bytes, width: int) -> bool:
    assert char in (b"<", b"=", b">") and 1 <= width <= MAX_WIDTH
    prefix = char * width
    if not line.startswith(prefix):
        return False
    rest = line[width:]
    return not rest or rest[:1] in (b" ", b"\t", b"\r", b"\n")


def _blocks(data: bytes, width: int) -> list[_Block]:
    assert len(data) <= MAX_BLOB_BYTES and 1 <= width <= MAX_WIDTH
    lines = data.splitlines(keepends=True)
    if len(lines) > MAX_LINES:
        raise ValueError(f"committed blob exceeds {MAX_LINES} lines")
    found: list[_Block] = []
    start: int | None = None
    separated = False
    for number, line in enumerate(lines, 1):
        if _is_marker(line, b"<", width):
            start, separated = number, False
            continue
        if start is None:
            continue
        if not separated and _is_marker(line, b"=", width):
            separated = True
            continue
        if separated and _is_marker(line, b">", width):
            found.append((start, number, b"".join(lines[start - 1:number])))
            start, separated = None, False
            if len(found) > MAX_BLOCKS:
                raise ValueError(f"committed blob exceeds {MAX_BLOCKS} complete conflict blocks")
    return found


def _introduced(path: str, before: bytes | None, after: bytes | None, base_width: int, width: int) -> list[dict[str, Any]]:
    if after is None:
        return []
    existing = Counter(block[2] for block in _blocks(before or b"", base_width))
    rows: list[dict[str, Any]] = []
    for start, end, content in _blocks(after, width):
        if existing[content]:
            existing[content] -= 1
            continue
        rows.append({
            "path": path, "line": start, "end_line": end, "marker_width": width,
            "text": content.decode("utf-8", "backslashreplace"),
        })
    return rows


def build_report(
    repo: Path, base: str, submission: str, *, paths: Sequence[str] = (),
    marker_widths: Sequence[tuple[str, int]] = (), timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    assert isinstance(repo, Path) and 0 < timeout <= 60
    selected, overrides = _paths(paths), _overrides(marker_widths)
    root, env, base_oid, submission_oid = _open_repo(repo, base, submission, timeout)
    changed = _changed_paths(root, env, base_oid, submission_oid, selected, timeout)
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="committed-conflict-markers-") as temporary:
        temporary_path = Path(temporary)
        before_widths = _widths(root, env, base_oid, changed, overrides, timeout, temporary_path / "base-index")
        after_widths = _widths(root, env, submission_oid, changed, overrides, timeout, temporary_path / "submission-index")
        for path in changed:
            before = _blob(root, env, base_oid, path, timeout)
            after = _blob(root, env, submission_oid, path, timeout)
            rows.extend(_introduced(path, before, after, before_widths[path], after_widths[path]))
    assert len(rows) <= MAX_PATHS * MAX_BLOCKS
    return {
        "schema": SCHEMA, "ok": not rows, "repo": str(root), "base": base_oid,
        "submission": submission_oid, "files_changed": len(changed), "introduced_count": len(rows),
        "blocks": rows,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"Committed conflict markers: {'PASS' if report['ok'] else 'FAIL'}",
        f"base={report['base']} submission={report['submission']} "
        f"files_changed={report['files_changed']} introduced_count={report['introduced_count']}",
    ]
    for row in report["blocks"]:
        lines.append(f"{row['path']}:{row['line']}-{row['end_line']} marker_width={row['marker_width']}")
        lines.extend("  " + line for line in row["text"].splitlines())
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(
            args.repo, args.base, args.submission, paths=args.path,
            marker_widths=args.marker_width, timeout=args.timeout,
        )
        rendered = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(rendered)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _commit_files(repo: Path, files: Mapping[str, str], message: str) -> str:
    env = git_env(SEED_NAME, SEED_EMAIL)
    for path, content in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    run_git(["add", "-A", "--", "."], cwd=repo, env=env, timeout=5)
    run_git(["commit", "-q", "-m", message], cwd=repo, env=env, timeout=5)
    return run_git(["rev-parse", "HEAD"], cwd=repo, env=env, timeout=5).stdout.decode("ascii").strip()


def _block(content: str, width: int = 7, label: str = "submission") -> str:
    return f"{'<' * width} HEAD\nbase side\n{'=' * width}\n{content}\n{'>' * width} {label}\n"


def _dst_fixture(root: Path) -> tuple[Path, str, str]:
    repo = root / "fixture"
    original = _block("original\n", label="original")
    base = seed_commit(repo, {
        ".gitattributes": "wide.txt conflict-marker-size=9\n",
        "existing.txt": original,
        "wide.txt": "stable\n",
        "new-path.txt": "absent later\n",
        "custom.txt": "stable\n",
        "removed.txt": original,
    }, "base")
    submission = _commit_files(repo, {
        "existing.txt": "prefix\n" + original + "=======\n" + _block("introduced\n")
        + "<<<<<<< incomplete\n=======\n",
        "wide.txt": _block("wide\n", width=9),
        "new-path.txt": "new\n",
        "custom.txt": _block("custom\n", width=5),
        "removed.txt": "removed\n",
        "added.txt": _block("added\n"),
    }, "submission")
    assert base != submission
    return repo, base, submission


def _dst_parser() -> None:
    code, output, errors = _capture(("--help",))
    assert code == 0 and not errors
    assert all(flag in output for flag in ("--json", "--strict", "--out", "--marker-width"))
    for argv in ((), ("--base", "HEAD"), ("--base", "HEAD", "--submission", "HEAD", "--marker-width", "x=0")):
        code, output, errors = _capture(argv)
        assert code == 2 and not output and "error:" in errors


def _dst_report(repo: Path, base: str, submission: str) -> None:
    argv = ("--repo", str(repo), "--base", base, "--submission", submission)
    first = build_report(repo, base, submission)
    second = build_report(repo, base, submission)
    assert first == second and first["schema"] == SCHEMA
    assert not first["ok"] and first["introduced_count"] == 3
    assert [(row["path"], row["marker_width"]) for row in first["blocks"]] == [
        ("added.txt", 7), ("existing.txt", 7), ("wide.txt", 9),
    ]
    assert first["blocks"][1]["text"] == _block("introduced\n")
    selected = build_report(repo, base, submission, paths=("existing.txt",))
    assert selected["introduced_count"] == 1 and selected["files_changed"] == 1
    custom = build_report(repo, base, submission, paths=("custom.txt",), marker_widths=(("custom.txt", 5),))
    assert custom["introduced_count"] == 1 and custom["blocks"][0]["marker_width"] == 5
    clean = build_report(repo, base, base)
    assert clean["ok"] and clean["introduced_count"] == 0
    code, output, errors = _capture((*argv, "--json"))
    assert code == 0 and not errors and output == canon(json.loads(output)) + "\n"


def _dst_cli_and_faults(root: Path, repo: Path, base: str, submission: str) -> None:
    target = root / "nested" / "markers.json"
    argv = ("--repo", str(repo), "--base", base, "--submission", submission, "--json", "--strict")
    code, output, errors = _capture((*argv, "--out", str(target)))
    report = json.loads(target.read_text(encoding="utf-8"))
    assert code == 1 and not output and not errors and report["introduced_count"] == 3
    code, output, errors = _capture((*argv, "--path", "wide.txt"))
    assert code == 1 and not errors and json.loads(output)["introduced_count"] == 1
    with patch(f"{__name__}.run_git", side_effect=subprocess.TimeoutExpired("git", 0.01)):
        code, output, errors = _capture(argv)
    assert code == 2 and not output and "error:" in errors
    real_git = run_git

    def failed_diff(args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "diff":
            return subprocess.CompletedProcess(args, 128, b"", b"injected diff failure")
        return real_git(args, **kwargs)

    with patch(f"{__name__}.run_git", new=failed_diff):
        code, output, errors = _capture(argv)
    assert code == 2 and not output and "injected diff failure" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_parser()
    with tempfile.TemporaryDirectory(prefix="committed-conflict-markers-dst-", dir=root) as raw:
        workspace = Path(raw)
        repo, base, submission = _dst_fixture(workspace)
        _dst_report(repo, base, submission)
        _dst_cli_and_faults(workspace, repo, base, submission)
        args = build_parser().parse_args(("--base", base, "--submission", submission))
        assert args.repo == Path(".") and args.timeout == DEFAULT_TIMEOUT
        assert args.path == [] and args.marker_width == [] and args.out is None
        assert not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
