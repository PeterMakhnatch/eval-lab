from __future__ import annotations

import argparse
import re
import subprocess
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from . import rt_common
from .rt_common import canon, run_git

OBJECT_ID = re.compile(rb"([0-9a-f]{40}|[0-9a-f]{64})\n")


class Report(TypedDict):
    seed: str
    branch_commit: str | None
    tag_commit: str | None
    status: str
    ok: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seed_ref_ambiguity",
        description="Compare the commits named by exact branch and tag refs (requires Git 2.43+).",
        epilog="Exit: 0 resolved or advisory finding, 1 finding with --strict, 2 usage or probe error.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="worktree root or Git directory (default: .)")
    parser.add_argument("--seed", required=True, help="unqualified name, refs/heads/..., or refs/tags/...")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 for an ambiguous or missing seed")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _git_env(repo: Path) -> dict[str, str]:
    assert isinstance(repo, Path)
    root = repo.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"repository is not a directory: {root}")
    gitdir = root / ".git"
    env = rt_common.git_env(rt_common.SEED_NAME, rt_common.SEED_EMAIL)
    env.update(
        GIT_DIR=str(gitdir if gitdir.exists() else root),
        GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
    )
    return env


def _raise_git(operation: str, proc: subprocess.CompletedProcess[bytes]) -> None:
    tail = proc.stderr[-400:].decode("utf-8", "replace")
    raise RuntimeError(f"git {operation} failed ({proc.returncode}): {tail}")


def _selected_refs(seed: str, env: dict[str, str]) -> tuple[tuple[str, str], ...]:
    assert isinstance(seed, str)
    if seed.startswith("refs/heads/"):
        selected = (("branch", seed),)
    elif seed.startswith("refs/tags/"):
        selected = (("tag", seed),)
    elif seed.startswith("refs/"):
        raise ValueError("qualified seeds must use refs/heads/... or refs/tags/...")
    else:
        selected = (("branch", f"refs/heads/{seed}"), ("tag", f"refs/tags/{seed}"))
    probe = run_git(["check-ref-format", selected[0][1]], env=env, check=False)
    if probe.returncode == 1:
        raise ValueError(f"invalid Git ref name for seed {seed!r}")
    if probe.returncode != 0:
        _raise_git("check-ref-format", probe)
    return selected


def _object_id(raw: bytes, description: str) -> str:
    match = OBJECT_ID.fullmatch(raw)
    if match is None:
        raise ValueError(f"Git returned an invalid object ID for {description}")
    return match[1].decode("ascii")


def _ref_commit(env: dict[str, str], ref: str) -> str | None:
    exists = run_git(["show-ref", "--exists", ref], env=env, check=False)
    if exists.returncode == 2:
        return None
    if exists.returncode != 0:
        _raise_git(f"show-ref {ref}", exists)
    raw = run_git(["show-ref", "--verify", "--hash", ref], env=env).stdout
    oid = _object_id(raw, ref)
    peeled = run_git(["rev-parse", "--verify", f"{oid}^{{commit}}"], env=env, check=False)
    if peeled.returncode != 0:
        _raise_git(f"resolve {ref} to a commit", peeled)
    return _object_id(peeled.stdout, ref)


def build_report(repo: Path, seed: str) -> Report:
    env = _git_env(repo)
    commits: dict[str, str | None] = {"branch": None, "tag": None}
    for namespace, ref in _selected_refs(seed, env):
        commits[namespace] = _ref_commit(env, ref)
    branch = commits["branch"]
    tag = commits["tag"]
    if branch is None and tag is None:
        status = "missing"
    elif branch is not None and tag is not None and branch != tag:
        status = "ambiguous"
    else:
        status = "resolved"
    return {
        "seed": seed,
        "branch_commit": branch,
        "tag_commit": tag,
        "status": status,
        "ok": status == "resolved",
    }


def _text_report(report: Report) -> str:
    seed = report["seed"]
    branch = report["branch_commit"]
    tag = report["tag_commit"]
    if report["status"] == "ambiguous":
        assert branch is not None and tag is not None
        return (
            f"AMBIGUOUS seed {seed!r}: branch commit {branch}; tag commit {tag}. "
            f"Qualify with --seed refs/heads/{seed} or --seed refs/tags/{seed}."
        )
    if report["status"] == "missing":
        return f"MISSING seed {seed!r}: no ref exists in the selected namespace(s)"
    found = [f"{name} commit {value}" for name, value in (("branch", branch), ("tag", tag)) if value]
    return f"RESOLVED seed {seed!r}: " + "; ".join(found)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, args.seed)
        text = canon(report) if args.json else _text_report(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _dst_capture(*argv: str) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_commit(repo: Path, message: str) -> str:
    run_git(["commit", "-q", "--allow-empty", "-m", message], cwd=repo)
    return _object_id(run_git(["rev-parse", "HEAD"], cwd=repo).stdout, "HEAD")


def _dst_expect(repo: Path, seed: str, branch: str | None, tag: str | None, status: str) -> Report:
    report = build_report(repo, seed)
    assert report == {
        "seed": seed, "branch_commit": branch, "tag_commit": tag,
        "status": status, "ok": status == "resolved",
    }
    return report


def _dst_states(repo: Path, seed: str, first: str, second: str) -> Report:
    branch, tag = f"refs/heads/{seed}", f"refs/tags/{seed}"
    _dst_expect(repo, seed, None, None, "missing")
    run_git(["tag", seed, first], cwd=repo)
    _dst_expect(repo, seed, None, first, "resolved")
    run_git(["update-ref", branch, first], cwd=repo)
    _dst_expect(repo, seed, first, first, "resolved")
    run_git(["tag", "-f", "-a", "-m", "annotated", seed, first], cwd=repo)
    tag_object = _object_id(run_git(["show-ref", "--verify", "--hash", tag], cwd=repo).stdout, tag)
    assert tag_object != first
    same = _dst_expect(repo, seed, first, first, "resolved")
    args = ("--repo", str(repo), "--seed", seed, "--strict", "--json")
    assert _dst_capture(*args) == (0, canon(same) + "\n", "")
    run_git(["update-ref", branch, second, first], cwd=repo)
    run_git(["pack-refs", "--all"], cwd=repo)
    _dst_expect(repo, branch, second, None, "resolved")
    _dst_expect(repo, tag, None, first, "resolved")
    return _dst_expect(repo, seed, second, first, "ambiguous")


def _dst_cli(repo: Path, scratch: Path, report: Report) -> None:
    seed = report["seed"]
    args = ("--repo", str(repo), "--seed", seed)
    code, text, errors = _dst_capture("--help")
    assert code == 0 and not errors
    assert all(flag in text for flag in ("--repo", "--seed", "--json", "--strict", "--out"))
    expected = canon(report) + "\n"
    assert _dst_capture(*args, "--json") == (0, expected, "")
    output = scratch / "nested" / "report.json"
    assert _dst_capture(*args, "--json", "--strict", "--out", str(output)) == (1, "", "")
    assert output.read_bytes() == expected.encode("utf-8")
    code, text, errors = _dst_capture(*args, "--strict")
    assert code == 1 and not errors and "AMBIGUOUS" in text
    assert f"refs/heads/{seed}" in text and f"refs/tags/{seed}" in text


def _dst_faults(repo: Path, seed: str, tip: str) -> None:
    base = ("--repo", str(repo))
    for invalid in ("bad..name", "foo^{commit}", "refs/remotes/origin/main"):
        code, text, errors = _dst_capture(*base, "--seed", invalid)
        assert code == 2 and not text and "error:" in errors
    nested = repo / "not-a-repo"
    nested.mkdir()
    code, text, errors = _dst_capture("--repo", str(nested), "--seed", seed)
    assert code == 2 and not text and "error:" in errors
    tag = f"refs/tags/{seed}"
    blob = _object_id(run_git(["hash-object", "-w", "--stdin"], cwd=repo, data=b"blob").stdout, tag)
    run_git(["update-ref", tag, blob], cwd=repo)
    code, text, errors = _dst_capture(*base, "--seed", seed)
    assert code == 2 and not text and tag in errors
    (repo / ".git" / tag).write_text("1" * len(tip) + "\n", encoding="ascii")
    code, text, errors = _dst_capture(*base, "--seed", seed, "--strict", "--json")
    assert code == 2 and not text and "error:" in errors
    _dst_expect(repo, f"refs/heads/{seed}", tip, None, "resolved")


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root, prefix="seed-ref-dst-") as raw:
        scratch = Path(raw).resolve()
        repo = scratch / "seed repo"
        run_git(["init", "-q", "-b", "fixture", "--template=", str(repo)])
        first, second = _dst_commit(repo, "first"), _dst_commit(repo, "second")
        assert first != second
        _dst_expect(repo, "fixture", second, None, "resolved")
        seed = "release/v1"
        conflict = _dst_states(repo, seed, first, second)
        _dst_cli(repo, scratch, conflict)
        bare = scratch / "bare.git"
        run_git(["clone", "--bare", "--local", str(repo), str(bare)])
        assert build_report(bare, seed) == conflict
        _dst_faults(repo, seed, second)


if __name__ == "__main__":
    raise SystemExit(main())
