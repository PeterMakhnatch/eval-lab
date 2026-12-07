from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple, TypedDict
from unittest.mock import patch

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, run_git, seed_commit

SCHEMA = 1
REPLACE_PREFIX = "refs/replace/"
MAX_REPLACE_REFS = 10_000
MAX_REPLACE_DEPTH = 5
MAX_PARENTS = 1_024
GIT_TIMEOUT = 60.0
MODES = {
    "disabled": ("--no-replace-objects",),
    "enabled": ("-c", "core.useReplaceRefs=true"),
}
_OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class View(TypedDict):
    commit: str
    tree: str
    parents: list[str]


class Report(TypedDict):
    schema: int
    repo: str
    revision: str
    disabled: View
    enabled: View
    changed: list[str]
    commit_replace_refs: list[str]
    other_replace_refs: int
    replace_refs: int
    ok: bool


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.seed_replacement_refs",
        description=(
            "Read the selected seed commit with Git replacements enabled and disabled "
            "and report changed commit, tree, or parent IDs."
        ),
        epilog="Exit: 0 advisory or pass, 1 changed IDs with --strict, 2 Git, revision, or output error.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="Git repository to inspect (default: .)")
    parser.add_argument("--commit", default="HEAD", help="revision that selects the seed commit (default: HEAD)")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 if replacements change the seed commit")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _git(repo: Path, mode: str, *args: str, accept: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
    assert repo.is_absolute() and mode in MODES and args and accept
    env = git_env(SEED_NAME, SEED_EMAIL)
    env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0")
    result = run_git(["--no-pager", *MODES[mode], *args], cwd=repo, env=env, timeout=GIT_TIMEOUT, check=False)
    if result.returncode not in accept:
        message = result.stderr[-400:].decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {args[0]} failed ({result.returncode}) with replacements {mode}: {message}")
    return result


def _resolve(repo: Path, mode: str, revision: str) -> str:
    result = _git(
        repo, mode, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{revision}^{{commit}}",
        accept=(0, 1),
    )
    if result.returncode == 1:
        raise ValueError(f"revision {revision!r} does not name a commit with replacements {mode}")
    oid = result.stdout.removesuffix(b"\n")
    if not _OID.fullmatch(oid):
        raise ValueError("git rev-parse returned an invalid commit ID")
    return oid.decode("ascii")


def _view(repo: Path, mode: str, revision: str) -> View:
    commit = _resolve(repo, mode, revision)
    lines = _git(repo, mode, "cat-file", "commit", commit).stdout.split(b"\n", MAX_PARENTS + 2)
    tree = lines[0].removeprefix(b"tree ")
    if not lines[0].startswith(b"tree ") or not _OID.fullmatch(tree):
        raise ValueError(f"commit {commit} has no valid tree header with replacements {mode}")
    parents: list[str] = []
    for line in lines[1 : MAX_PARENTS + 2]:
        if not line.startswith(b"parent "):
            break
        parent = line.removeprefix(b"parent ")
        if not _OID.fullmatch(parent):
            raise ValueError(f"commit {commit} has an invalid parent header with replacements {mode}")
        parents.append(parent.decode("ascii"))
    else:
        raise ValueError(f"commit {commit} header is truncated or has more than {MAX_PARENTS} parents")
    assert len(parents) <= MAX_PARENTS
    return {"commit": commit, "tree": tree.decode("ascii"), "parents": parents}


def _replace_refs(repo: Path) -> tuple[dict[str, str], int]:
    rows = _git(
        repo, "disabled", "for-each-ref", f"--count={MAX_REPLACE_REFS + 1}",
        "--format=%(objectname) %(refname)", REPLACE_PREFIX,
    ).stdout.splitlines()
    if len(rows) > MAX_REPLACE_REFS:
        raise ValueError(f"repository has more than {MAX_REPLACE_REFS} replacement refs")
    prefix = REPLACE_PREFIX.encode("ascii")
    targets: dict[str, str] = {}
    for row in rows:
        target, separator, name = row.partition(b" ")
        if not separator or not name.startswith(prefix) or not _OID.fullmatch(target):
            raise ValueError("git for-each-ref returned an invalid replacement ref row")
        replaced = name.removeprefix(prefix)
        if _OID.fullmatch(replaced):
            targets[replaced.decode("ascii")] = target.decode("ascii")
    return targets, len(rows)


def _commit_chain(commit: str, targets: Mapping[str, str]) -> list[str]:
    chain: list[str] = []
    oid = commit
    for _ in range(MAX_REPLACE_DEPTH):
        name = REPLACE_PREFIX + oid
        if oid not in targets or name in chain:
            break
        chain.append(name)
        oid = targets[oid]
    return chain


def build_report(repo: Path, revision: str = "HEAD") -> Report:
    assert isinstance(repo, Path)
    if not revision or "\x00" in revision:
        raise ValueError("revision must be nonempty and contain no NUL")
    repo = repo.resolve(strict=True)
    disabled = _view(repo, "disabled", revision)
    enabled = _view(repo, "enabled", revision)
    targets, total = _replace_refs(repo)
    chain = _commit_chain(disabled["commit"], targets)
    assert len(chain) <= len(targets) <= total
    differs = (
        ("commit", disabled["commit"] != enabled["commit"]),
        ("tree", disabled["tree"] != enabled["tree"]),
        ("parents", disabled["parents"] != enabled["parents"]),
    )
    changed = [name for name, differ in differs if differ]
    if changed and total == 0:
        raise ValueError("replacement refs changed during the read; no replacement ref explains the difference")
    return {
        "schema": SCHEMA, "repo": str(repo), "revision": revision,
        "disabled": disabled, "enabled": enabled, "changed": changed,
        "commit_replace_refs": chain, "other_replace_refs": total - len(chain),
        "replace_refs": total, "ok": not changed,
    }


def _text_field(name: str, before: str, after: str) -> str:
    return f"  {name}: {before}" if before == after else f"  {name}: {before} -> {after}"


def format_text(report: Report) -> str:
    disabled, enabled = report["disabled"], report["enabled"]
    verdict = (
        "tree and parent IDs match with replacements enabled and disabled" if report["ok"]
        else "replacements change " + ", ".join(report["changed"])
    )
    return "\n".join((
        f"{'PASS' if report['ok'] else 'FAIL'} {report['repo']} {report['revision']}: {verdict}",
        _text_field("commit", disabled["commit"], enabled["commit"]),
        _text_field("tree", disabled["tree"], enabled["tree"]),
        _text_field("parents", " ".join(disabled["parents"]) or "none", " ".join(enabled["parents"]) or "none"),
        f"  replace refs: {report['replace_refs']} total, "
        f"on the selected commit: {', '.join(report['commit_replace_refs']) or 'none'}, "
        f"other: {report['other_replace_refs']}",
    ))


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, args.commit)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


class _Fixture(NamedTuple):
    repo: Path
    base: str
    seed: str
    base_tree: str
    seed_tree: str
    blob: str
    alt_tree: str
    alt_parents: str
    reworded: str


def _dst_cli(*argv: str) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_git(repo: Path, *args: str) -> list[str]:
    return run_git(list(args), cwd=repo).stdout.decode("ascii").split()


def _dst_ref(replaced: str, target: str | None = None) -> str:
    name = REPLACE_PREFIX + replaced
    return f"delete {name}\n" if target is None else f"update {name} {target}\n"


def _dst_refs(repo: Path, *commands: str) -> None:
    assert commands
    run_git(["update-ref", "--stdin"], cwd=repo, data="".join(commands).encode("ascii"))


def _dst_fixture(repo: Path) -> _Fixture:
    base = seed_commit(repo, {"a.txt": "one\n"}, "seed: base")
    (repo / "b.txt").write_text("two\n", encoding="utf-8")
    _dst_git(repo, "add", "b.txt")
    _dst_git(repo, "commit", "-q", "-m", "seed: replacement probe")
    seed, seed_tree, base_tree, blob = _dst_git(
        repo, "rev-parse", "HEAD", "HEAD^{tree}", f"{base}^{{tree}}", "HEAD:a.txt"
    )
    alt_tree, = _dst_git(repo, "commit-tree", base_tree, "-p", base, "-m", "alternate tree")
    alt_parents, = _dst_git(repo, "commit-tree", seed_tree, "-m", "alternate parents")
    reworded, = _dst_git(repo, "commit-tree", seed_tree, "-p", base, "-m", "reworded")
    assert len({base, seed, alt_tree, alt_parents, reworded}) == 5 and seed_tree != base_tree
    return _Fixture(repo, base, seed, base_tree, seed_tree, blob, alt_tree, alt_parents, reworded)


def _dst_clean(fx: _Fixture) -> Report:
    report = build_report(fx.repo)
    assert canon(report) == canon(build_report(fx.repo, "HEAD"))
    assert report["ok"] and report["changed"] == [] and report["schema"] == SCHEMA
    assert report["replace_refs"] == report["other_replace_refs"] == 0 and report["commit_replace_refs"] == []
    assert report["disabled"] == report["enabled"] == {"commit": fx.seed, "tree": fx.seed_tree, "parents": [fx.base]}
    code, text, err = _dst_cli("--repo", str(fx.repo), "--strict", "--json")
    assert (code, err) == (0, "") and text == canon(report) + "\n"
    code, text, err = _dst_cli("--repo", str(fx.repo), "--commit", fx.base, "--strict")
    assert (code, err) == (0, "") and text.startswith("PASS ") and "  parents: none\n" in text
    return report


def _dst_unrelated(fx: _Fixture, clean: Report) -> None:
    _dst_refs(fx.repo, _dst_ref(fx.base, fx.alt_parents), _dst_ref(fx.seed_tree, fx.base_tree))
    code, text, err = _dst_cli("--repo", str(fx.repo), "--strict", "--json")
    assert (code, err) == (0, "")
    assert json.loads(text) == {**clean, "replace_refs": 2, "other_replace_refs": 2}
    related = build_report(fx.repo, fx.base)
    assert related["changed"] == ["tree"] and related["commit_replace_refs"] == [REPLACE_PREFIX + fx.base]
    assert related["enabled"]["tree"] == fx.seed_tree and related["other_replace_refs"] == 1
    _dst_refs(fx.repo, _dst_ref(fx.seed, fx.reworded))
    reworded = build_report(fx.repo)
    assert reworded == {
        **clean, "replace_refs": 3, "other_replace_refs": 2, "commit_replace_refs": [REPLACE_PREFIX + fx.seed],
    }


def _dst_changes(fx: _Fixture, output: Path) -> None:
    args = ("--repo", str(fx.repo))
    _dst_refs(fx.repo, _dst_ref(fx.seed, fx.alt_tree))
    code, text, err = _dst_cli(*args, "--json")
    report = json.loads(text)
    assert (code, err) == (0, "") and not report["ok"] and report["changed"] == ["tree"]
    assert report["enabled"] == {"commit": fx.seed, "tree": fx.base_tree, "parents": [fx.base]}
    assert report["disabled"]["tree"] == fx.seed_tree and report["other_replace_refs"] == 2
    assert _dst_cli(*args, "--strict", "--json", "--out", str(output)) == (1, "", "")
    assert output.read_text(encoding="utf-8") == text == canon(report) + "\n"
    code, text, err = _dst_cli(*args, "--strict")
    assert (code, err) == (1, "") and text.startswith("FAIL ")
    assert f"  tree: {fx.seed_tree} -> {fx.base_tree}\n" in text and f"  parents: {fx.base}\n" in text
    _dst_git(fx.repo, "config", "core.useReplaceRefs", "false")
    _dst_refs(fx.repo, _dst_ref(fx.seed, fx.reworded), _dst_ref(fx.reworded, fx.alt_parents))
    chained = build_report(fx.repo)
    assert chained["changed"] == ["parents"] and chained["enabled"]["parents"] == []
    assert chained["commit_replace_refs"] == [REPLACE_PREFIX + fx.seed, REPLACE_PREFIX + fx.reworded]
    assert chained["replace_refs"] == 4 and chained["other_replace_refs"] == 2
    _dst_refs(fx.repo, *(_dst_ref(oid) for oid in (fx.base, fx.seed_tree, fx.seed, fx.reworded)))
    assert build_report(fx.repo)["replace_refs"] == 0


def _dst_tag(fx: _Fixture) -> None:
    _dst_git(fx.repo, "tag", "-a", "-m", "seed", "seed-tag", fx.seed)
    _dst_git(fx.repo, "tag", "-a", "-m", "base", "base-tag", fx.base)
    seed_tag, base_tag = _dst_git(fx.repo, "rev-parse", "seed-tag", "base-tag")
    assert build_report(fx.repo, "seed-tag")["ok"]
    _dst_refs(fx.repo, _dst_ref(seed_tag, base_tag))
    report = build_report(fx.repo, "seed-tag")
    assert report["changed"] == ["commit", "tree", "parents"] and report["disabled"]["commit"] == fx.seed
    assert report["enabled"] == {"commit": fx.base, "tree": fx.base_tree, "parents": []}
    assert report["commit_replace_refs"] == [] and report["other_replace_refs"] == 1
    head = build_report(fx.repo)
    assert head["ok"] and head["replace_refs"] == head["other_replace_refs"] == 1
    _dst_refs(fx.repo, _dst_ref(seed_tag))


def _dst_fault(subcommand: str, outcome: bytes | Exception) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    real = run_git

    def fake(args: Sequence[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        if subcommand not in args:
            return real(args, **options)
        if isinstance(outcome, Exception):
            raise outcome
        return subprocess.CompletedProcess(list(args), 0, outcome, b"")

    return fake


def _dst_faults(fx: _Fixture) -> None:
    args = ("--repo", str(fx.repo), "--json")
    usage = (
        (*args, "--commit", "missing-revision"), (*args, "--commit", ""), (*args, "--commit", "HEAD:a.txt"),
        ("--repo", str(fx.repo / "absent")), (*args, "--commit"),
    )
    for argv in usage:
        code, text, err = _dst_cli(*argv)
        assert (code, text) == (2, "") and "error:" in err, argv
    _dst_refs(fx.repo, _dst_ref(fx.seed, fx.alt_tree), _dst_ref(fx.base, fx.reworded))
    faults: tuple[tuple[str, bytes | Exception, str], ...] = (
        ("rev-parse", subprocess.TimeoutExpired(["git"], GIT_TIMEOUT), "timed out"),
        ("rev-parse", b"not-an-oid\n", "invalid commit ID"),
        ("cat-file", b"garbage\n", "no valid tree header"),
        ("cat-file", f"tree {fx.seed_tree}\nparent zz\n".encode("ascii"), "invalid parent header"),
        ("cat-file", f"tree {fx.seed_tree}\nparent {fx.base}".encode("ascii"), "truncated"),
        ("for-each-ref", b"", "changed during the read"),
        ("for-each-ref", b"bogus\n", "invalid replacement ref row"),
        ("for-each-ref", OSError("injected ref store fault"), "injected ref store fault"),
    )
    for subcommand, outcome, expected in faults:
        with patch(f"{__name__}.run_git", side_effect=_dst_fault(subcommand, outcome)):
            code, text, err = _dst_cli(*args, "--strict")
        assert (code, text) == (2, "") and expected in err, (subcommand, err)
    for limit, expected in (("MAX_REPLACE_REFS", "more than 1 replacement refs"), ("MAX_PARENTS", "truncated or has")):
        with patch(f"{__name__}.{limit}", 1 if limit == "MAX_REPLACE_REFS" else 0):
            code, text, err = _dst_cli(*args)
        assert (code, text) == (2, "") and expected in err, (limit, err)
    _dst_refs(fx.repo, _dst_ref(fx.seed, fx.blob))
    code, text, err = _dst_cli(*args, "--strict")
    assert (code, text) == (2, "") and "replacements enabled" in err
    assert _dst_cli(*args, "--commit", fx.base, "--strict")[0] == 1


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="seed-replace-dst-", dir=root) as raw:
        scratch = Path(raw).resolve()
        code, text, err = _dst_cli("--help")
        assert (code, err) == (0, "")
        assert all(flag in text for flag in ("--repo", "--commit", "--json", "--strict", "--out"))
        fx = _dst_fixture(scratch / "seed repo")
        clean = _dst_clean(fx)
        _dst_unrelated(fx, clean)
        _dst_changes(fx, scratch / "nested" / "report.json")
        _dst_tag(fx)
        _dst_faults(fx)
    args = build_parser().parse_args(())
    assert args.repo == Path(".") and args.commit == "HEAD" and args.out is None
    assert not args.json and not args.strict


if __name__ == "__main__":
    raise SystemExit(main())
