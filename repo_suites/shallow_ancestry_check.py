from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, run_git

_MAX_COMMITS = 1_000_000
_MAX_SHALLOW_BYTES = 8 * 1024 * 1024
_OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class _GitQuery:
    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.command = [
            "--no-pager", "--no-replace-objects",
            "-c", "core.commitGraph=false", "-c", "advice.graftFileDeprecated=false",
        ]
        self.env = git_env(SEED_NAME, SEED_EMAIL)
        self.env.update({
            "GIT_GRAFT_FILE": os.devnull,
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_OPTIONAL_LOCKS": "0",
        })

    def run(self, *args: str, accept: tuple[int, ...] | None = (0,)) -> subprocess.CompletedProcess[bytes]:
        try:
            result = run_git(
                [*self.command, *args], cwd=self.repo, env=self.env, timeout=60, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise OSError(f"git {args[0]} timed out") from exc
        if accept is not None and result.returncode not in accept:
            message = result.stderr[:4096].decode("utf-8", errors="replace").strip()
            raise OSError(f"git {args[0]} failed ({result.returncode}): {message}")
        return result

    def resolve(self, revision: str) -> str | None:
        if not revision or "\x00" in revision:
            raise ValueError("revision must be nonempty and contain no NUL")
        result = self.run(
            "rev-parse", "--verify", "--quiet", "--end-of-options", f"{revision}^{{commit}}",
            accept=(0, 1),
        )
        if result.returncode == 1:
            return None
        oid = result.stdout.strip()
        if not _OID.fullmatch(oid):
            raise OSError("git rev-parse returned an invalid commit OID")
        return oid.decode("ascii")

    def shallow_path(self) -> Path:
        result = self.run("rev-parse", "--path-format=absolute", "--git-path", "shallow")
        if not result.stdout.endswith(b"\n"):
            raise OSError("git rev-parse returned an invalid shallow path")
        path = Path(os.fsdecode(result.stdout[:-1]))
        if not path.is_absolute():
            raise OSError("git rev-parse returned a nonabsolute shallow path")
        return path


def _read_shallow(path: Path, oid_length: int) -> set[bytes]:
    try:
        with path.open("rb") as handle:
            data = handle.read(_MAX_SHALLOW_BYTES + 1)
    except FileNotFoundError:
        return set()
    if len(data) > _MAX_SHALLOW_BYTES:
        raise OSError("shallow file exceeds query limit")
    boundaries = set(data.splitlines())
    if any(len(oid) != oid_length or not _OID.fullmatch(oid) for oid in boundaries):
        raise OSError("invalid shallow commit OID")
    return boundaries


def _walk_status(git: _GitQuery, base_oid: str, tip_oid: str) -> tuple[str, str | None]:
    path = git.shallow_path()
    boundaries = _read_shallow(path, len(tip_oid))
    result = git.run("rev-list", "--missing=print", f"--max-count={_MAX_COMMITS + 1}", tip_oid, "--")
    base = base_oid.encode("ascii")
    shallow = missing = None
    count = 0
    for count, line in enumerate(BytesIO(result.stdout), start=1):
        if count > _MAX_COMMITS:
            raise OSError("commit walk exceeds query limit")
        oid = line.removesuffix(b"\n")
        if oid == base:
            return "ancestor", None
        if oid.startswith(b"?"):
            missing = oid[1:].decode("ascii")
        elif oid in boundaries:
            shallow = oid.decode("ascii")
    if not count or _read_shallow(path, len(tip_oid)) != boundaries:
        raise OSError("commit walk was empty or shallow history changed during the walk")
    if missing is not None:
        return "missing_commit", missing
    if shallow is not None:
        return "shallow_boundary", shallow
    return "not_ancestor", None


def check_ancestry(repo: Path, base: str, tip: str) -> dict[str, str | bool | int | None]:
    git = _GitQuery(repo)
    base_oid = git.resolve(base)
    tip_oid = base_oid if tip == base else git.resolve(tip)
    frontier_oid = None
    if base_oid is None or tip_oid is None:
        status = "missing_commit"
    elif base_oid == tip_oid or git.run(
        "merge-base", "--is-ancestor", base_oid, tip_oid, accept=None,
    ).returncode == 0:
        status = "ancestor"
    else:
        status, frontier_oid = _walk_status(git, base_oid, tip_oid)
    return {
        "schema": 1, "base": base, "tip": tip, "base_oid": base_oid, "tip_oid": tip_oid,
        "status": status, "ok": status == "ancestor", "frontier_oid": frontier_oid,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.shallow_ancestry_check",
        description="Check whether BASE is an ancestor of TIP using only local Git history.",
        allow_abbrev=False,
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="local Git repository (default: current directory)")
    parser.add_argument("--base", required=True, help="candidate ancestor commit or revision")
    parser.add_argument("--tip", default="HEAD", help="descendant commit or revision (default: HEAD)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless ancestry is proven")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check_ancestry(args.repo, args.base, args.tip)
        if args.json:
            text = canon(report)
        else:
            text = (
                f"{report['status']}: base={args.base!r} ({report['base_oid'] or 'unresolved'}) "
                f"tip={args.tip!r} ({report['tip_oid'] or 'unresolved'})"
            )
            if report["frontier_oid"] is not None:
                text += f" frontier={report['frontier_oid']}"
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_git(repo: Path, *args: str, data: bytes | None = None) -> str:
    env = git_env("Ancestry DST", "ancestry@repo-suites.invalid", "1700000000 +0000")
    result = run_git(args, cwd=repo, env=env, data=data, timeout=1.0)
    return result.stdout.decode("ascii").strip()


def _dst_graph(repo: Path) -> tuple[str, str, str, str, str, str]:
    repo.mkdir()
    _dst_git(repo, "init", "-q", "--template=", "--object-format=sha1", "--initial-branch=main")
    tree = _dst_git(repo, "mktree", data=b"")
    initial = _dst_git(repo, "commit-tree", tree, "-m", "initial")
    cut = _dst_git(repo, "commit-tree", tree, "-p", initial, "-m", "cut")
    first = _dst_git(repo, "commit-tree", tree, "-p", cut, "-m", "first")
    second = _dst_git(repo, "commit-tree", tree, "-p", initial, "-m", "second")
    merge = _dst_git(repo, "commit-tree", tree, "-p", first, "-p", second, "-m", "merge")
    unrelated_root = _dst_git(repo, "commit-tree", tree, "-m", "unrelated root")
    unrelated = _dst_git(repo, "commit-tree", tree, "-p", unrelated_root, "-m", "unrelated tip")
    _dst_git(repo, "update-ref", "refs/heads/main", merge)
    _dst_git(repo, "update-ref", "refs/heads/unrelated", unrelated)
    return initial, cut, first, second, merge, unrelated


def _dst_expect(report: dict[str, str | bool | int | None], status: str, base_oid: str | None, tip_oid: str | None) -> None:
    assert report["status"] == status, report
    assert report["ok"] is (status == "ancestor"), report
    assert report["base_oid"] == base_oid and report["tip_oid"] == tip_oid, report


def _dst_invoke(*args: str) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(args)
        except SystemExit as exc:
            code = exc.code
    assert isinstance(code, int)
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_cli_report(repo: Path, base: str, tip: str, status: str, base_oid: str | None, tip_oid: str | None) -> str:
    args = ("--repo", str(repo), "--base", base, "--tip", tip, "--json")
    code, output, errors = _dst_invoke(*args)
    assert code == 0 and not errors, (code, output, errors)
    report = json.loads(output)
    _dst_expect(report, status, base_oid, tip_oid)
    assert output == canon(report) + "\n"
    assert _dst_invoke(*args, "--strict") == (int(status != "ancestor"), output, "")
    return output


def _dst_cli_full(root: Path, repo: Path, initial: str, first: str, second: str, merge: str, missing: str) -> None:
    code, help_text, errors = _dst_invoke("--help")
    assert code == 0 and not errors
    assert all(flag in help_text for flag in ("--repo", "--base", "--tip", "--strict", "--json", "--out"))
    _dst_cli_report(repo, first, second, "not_ancestor", first, second)
    _dst_cli_report(repo, initial, missing, "missing_commit", initial, None)
    args = ("--repo", str(repo), "--base", initial)
    code, output, errors = _dst_invoke(*args, "--strict", "--json")
    assert code == 0 and not errors
    report = json.loads(output)
    _dst_expect(report, "ancestor", initial, merge)
    assert output == canon(report) + "\n"
    code, text, errors = _dst_invoke(*args)
    assert code == 0 and not errors and text.strip() and not text.lstrip().startswith("{")
    out = root / "report.json"
    assert _dst_invoke(*args, "--strict", "--json", "--out", str(out)) == (0, "", "")
    assert out.read_text(encoding="utf-8") == output
    out = root / "report.txt"
    assert _dst_invoke(*args, "--out", str(out)) == (0, "", "")
    assert out.read_text(encoding="utf-8") == text
    code, stdout, stderr = _dst_invoke("--repo", str(repo))
    assert code == 2 and not stdout and stderr and "Traceback" not in stderr
    code, stdout, stderr = _dst_invoke(*args, "--out", str(repo))
    assert code == 2 and not stdout and stderr and "Traceback" not in stderr


def _dst_promisor(root: Path, source: Path, initial: str, merge: str) -> None:
    repo = root / "promisor-repo"
    repo.mkdir()
    _dst_git(repo, "init", "-q", "--template=", "--object-format=sha1", "--initial-branch=main")
    tree = _dst_git(repo, "mktree", data=b"")
    assert _dst_git(repo, "commit-tree", tree, "-m", "initial") == initial
    _dst_git(repo, "update-ref", "refs/heads/main", initial)
    _dst_git(source, "config", "uploadpack.allowFilter", "true")
    for name, value in (
        ("core.repositoryformatversion", "1"),
        ("extensions.partialClone", "origin"),
        ("remote.origin.url", source.as_uri()),
        ("remote.origin.promisor", "true"),
        ("remote.origin.partialclonefilter", "blob:none"),
        ("protocol.allow", "never"),
        ("protocol.file.allow", "always"),
    ):
        _dst_git(repo, "config", name, value)
    objects = repo / ".git" / "objects"
    loose = objects / merge[:2] / merge[2:]
    _dst_expect(check_ancestry(repo, merge, "HEAD"), "missing_commit", None, initial)
    assert not loose.exists() and not any((objects / "pack").glob("*.pack"))


def _dst_cases(root: Path) -> None:
    repo = root / "graph-repo"
    initial, cut, first, second, merge, unrelated = _dst_graph(repo)
    missing = "refs/heads/dst-missing"
    for base, tip, status, base_oid, tip_oid in (
        (initial, first, "ancestor", initial, first),
        (first, first, "ancestor", first, first),
        (first, second, "not_ancestor", first, second),
        (first, initial, "not_ancestor", first, initial),
        ("HEAD^2", "HEAD", "ancestor", second, merge),
        (missing, first, "missing_commit", None, first),
        (first, missing, "missing_commit", first, None),
        (missing, missing, "missing_commit", None, None),
    ):
        _dst_expect(check_ancestry(repo, base, tip), status, base_oid, tip_oid)
    _dst_cli_full(root, repo, initial, first, second, merge, missing)
    _dst_promisor(root, repo, initial, merge)
    shallow = repo / ".git" / "shallow"
    shallow.write_text(f"{cut}\n{unrelated}\n", encoding="ascii")
    _dst_expect(check_ancestry(repo, initial, first), "shallow_boundary", initial, first)
    _dst_expect(check_ancestry(repo, cut, first), "ancestor", cut, first)
    _dst_expect(check_ancestry(repo, second, merge), "ancestor", second, merge)
    output = _dst_cli_report(repo, initial, first, "shallow_boundary", initial, first)
    out = root / "shallow-report.json"
    args = ("--repo", str(repo), "--base", initial, "--tip", first, "--strict", "--json", "--out", str(out))
    assert _dst_invoke(*args) == (1, "", "")
    assert out.read_text(encoding="utf-8") == output
    assert shallow.read_text(encoding="ascii") == f"{cut}\n{unrelated}\n"
    shallow.write_text(f"{unrelated}\n", encoding="ascii")
    _dst_expect(check_ancestry(repo, second, first), "not_ancestor", second, first)
    _dst_expect(check_ancestry(repo, initial, first), "ancestor", initial, first)
    assert shallow.read_text(encoding="ascii") == f"{unrelated}\n"
    shallow.unlink()
    parent_object = repo / ".git" / "objects" / cut[:2] / cut[2:]
    parent_object.unlink()
    report = check_ancestry(repo, initial, first)
    _dst_expect(report, "missing_commit", initial, first)
    assert report["frontier_oid"] == cut
    _dst_expect(check_ancestry(repo, initial, merge), "ancestor", initial, merge)
    code, stdout, stderr = _dst_invoke("--repo", str(root / "absent"), "--base", initial, "--json")
    assert code == 2 and not stdout and stderr and "Traceback" not in stderr


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="shallow-ancestry-", dir=root) as temporary:
        _dst_cases(Path(temporary).resolve())


if __name__ == "__main__":
    raise SystemExit(main())
