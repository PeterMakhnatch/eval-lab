from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import patch

from .rt_common import canon, run_git

SCHEMA = 1
GIT_TIMEOUT = 5.0
MAX_ENV_ENTRIES = 4096
MAX_REDIRECTS = 256
MAX_VALUE = 4096
MAX_ENV_BYTES = 1 << 20
MAX_ENV_LINES = 256
MAX_CONFIG_ITEMS = 64
MAX_FINDINGS = 8
PATH_ARGS = (
    "rev-parse",
    "--path-format=absolute",
    "--git-dir",
    "--git-common-dir",
    "--show-toplevel",
    "--git-path",
    "index",
)
HEAD_ARGS = ("rev-parse", "--verify", "--end-of-options", "HEAD")
EXACT = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
})
KINDS = frozenset({
    "worktree_redirect",
    "index_redirect",
    "git_dir_redirect",
    "common_dir_redirect",
    "redirect_unreadable",
})
FACETS = (
    ("worktree_redirect", "work_tree"),
    ("index_redirect", "index_file"),
    ("git_dir_redirect", "git_dir"),
    ("common_dir_redirect", "common_dir"),
)
CAUSE = {
    "worktree_redirect": ("GIT_WORK_TREE", "GIT_DIR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
                          "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_COMMON_DIR"),
    "index_redirect": ("GIT_INDEX_FILE", "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"),
    "git_dir_redirect": ("GIT_DIR", "GIT_COMMON_DIR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"),
    "common_dir_redirect": ("GIT_COMMON_DIR", "GIT_DIR"),
}
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class Context(NamedTuple):
    git_dir: str
    common_dir: str
    work_tree: str
    index_file: str
    head: str | None


def _is_redirect(key: str) -> bool:
    if key in EXACT:
        return True
    for prefix in ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"):
        if not key.startswith(prefix):
            continue
        suffix = key[len(prefix):]
        return len(suffix) <= 2 and suffix.isascii() and suffix.isdecimal() and int(suffix) <= MAX_CONFIG_ITEMS
    return False


def _redirects(env: Mapping[str, str]) -> dict[str, str]:
    found: dict[str, str] = {}
    scanned = 0
    for key, value in env.items():
        scanned += 1
        if scanned > MAX_ENV_ENTRIES:
            raise ValueError("environment exceeds the entry bound")
        if not isinstance(key, str) or not isinstance(value, str) or not _is_redirect(key):
            continue
        if len(value) > MAX_VALUE or "\n" in value or "\x00" in value:
            raise ValueError(f"inherited {key} is too long or contains a newline")
        found[key] = value
        if len(found) > MAX_REDIRECTS:
            raise ValueError("too many inherited Git redirect variables")
    return dict(sorted(found.items()))


def _check_config_count(redirects: Mapping[str, str]) -> None:
    raw = redirects.get("GIT_CONFIG_COUNT")
    if raw is None:
        return
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 2 or int(raw) > MAX_CONFIG_ITEMS:
        raise ValueError("GIT_CONFIG_COUNT must be an integer from 0 to 64")
    count = int(raw)
    for index in range(count):
        if f"GIT_CONFIG_KEY_{index}" not in redirects or f"GIT_CONFIG_VALUE_{index}" not in redirects:
            raise ValueError(f"GIT_CONFIG_COUNT={count} is missing pair {index}")


def _probe_env(redirects: Mapping[str, str]) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    env.update(redirects)
    return env


def _git(repo: Path, env: Mapping[str, str], args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    assert repo.is_absolute() and args
    try:
        return run_git(args, cwd=repo, env=env, timeout=GIT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("git command timed out") from exc
    except OSError as exc:
        raise ValueError(f"git is unavailable: {exc.strerror or exc}") from exc


def _one_path(raw: bytes, label: str) -> str:
    if raw.count(b"\n") != 1 or not raw.endswith(b"\n") or b"\0" in raw:
        raise ValueError(f"git {label} returned an unexpected path")
    text = raw[:-1].decode("utf-8", "strict")
    if not text or len(text) > MAX_VALUE or not Path(text).is_absolute():
        raise ValueError(f"git {label} did not return an absolute path")
    return text


def _paths(stdout: bytes) -> tuple[str, str, str, str]:
    lines = stdout.split(b"\n")
    if len(lines) != 5 or lines[4] != b"":
        raise ValueError("git rev-parse did not return four absolute paths")
    labels = ("git-dir", "git-common-dir", "toplevel", "index")
    parsed = tuple(_one_path(line + b"\n", label) for line, label in zip(lines[:4], labels, strict=True))
    assert len(parsed) == 4
    return parsed[0], parsed[1], parsed[2], parsed[3]


def _head_text(proc: subprocess.CompletedProcess[bytes]) -> str | None:
    if proc.returncode != 0:
        if proc.stdout:
            raise ValueError("git HEAD probe returned unexpected output")
        return None
    text = proc.stdout.decode("ascii", "strict").removesuffix("\n")
    if OID.fullmatch(text) is None or proc.stdout.count(b"\n") != 1:
        raise ValueError("git HEAD probe did not return one object ID")
    return text


def _probe(repo: Path, redirects: Mapping[str, str]) -> Context:
    env = _probe_env(redirects)
    paths = _git(repo, env, PATH_ARGS)
    if paths.returncode != 0:
        tail = paths.stderr[-200:].decode("utf-8", "replace").strip()
        raise ValueError(f"git rev-parse failed: {tail or paths.returncode}")
    git_dir, common_dir, work_tree, index_file = _paths(paths.stdout)
    return Context(git_dir, common_dir, work_tree, index_file, _head_text(_git(repo, env, HEAD_ARGS)))


def _resolved(base: Path, raw: str) -> str:
    path = Path(raw)
    if not path.is_absolute():
        path = base / path
    return str(path.resolve())


def _same(base: Path, left: str, right: str) -> bool:
    if not left or not right:
        return left == right
    return _resolved(base, left) == _resolved(base, right)


def _facet(ctx: Context, name: str) -> str:
    if name == "work_tree":
        return ctx.work_tree
    if name == "index_file":
        return ctx.index_file
    if name == "git_dir":
        return ctx.git_dir
    assert name == "common_dir"
    return ctx.common_dir


def _cause(repo: Path, kind: str, expected: str, redirects: Mapping[str, str]) -> str:
    if kind == "worktree_redirect":
        raw = redirects.get("GIT_WORK_TREE")
        if raw is not None and _resolved(repo, raw) != _resolved(repo, expected):
            return "GIT_WORK_TREE"
    if kind == "index_redirect":
        raw = redirects.get("GIT_INDEX_FILE")
        if raw is not None and _resolved(repo, raw) != _resolved(repo, expected):
            return "GIT_INDEX_FILE"
    for name in CAUSE[kind]:
        if name in redirects:
            return name
    names = sorted(redirects)
    assert names
    return names[0]


def _findings(
    repo: Path, expected: Context, effective: Context, redirects: Mapping[str, str], head_matches: bool,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for kind, field in FACETS:
        left, right = _facet(expected, field), _facet(effective, field)
        if _same(repo, left, right):
            continue
        findings.append({
            "kind": kind,
            "variable": _cause(repo, kind, left, redirects),
            "expected": left,
            "effective": right,
            "head_matches": head_matches,
        })
        assert len(findings) <= MAX_FINDINGS
    return findings


def _public(ctx: Context) -> dict[str, str | None]:
    return {
        "git_dir": ctx.git_dir,
        "common_dir": ctx.common_dir,
        "work_tree": ctx.work_tree,
        "index_file": ctx.index_file,
        "head": ctx.head,
    }


def _one_line_error(text: str) -> str:
    return " ".join(text.split())[:200] or "unknown error"


def _assemble(
    repo: Path,
    expected: Context,
    effective: Context,
    redirects: Mapping[str, str],
    error: str,
    head_matches: bool | None,
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    assert len(findings) <= MAX_FINDINGS
    assert error == "" or findings
    report = {
        "schema": SCHEMA,
        "repo": str(repo),
        "ok": not findings,
        "head_matches": head_matches,
        "error": error,
        "inherited": [{"name": name, "value": redirects[name]} for name in sorted(redirects)],
        "expected": _public(expected),
        "effective": _public(effective),
        "findings": findings,
    }
    assert report["ok"] is (not findings)
    assert all(row["kind"] in KINDS for row in findings)
    return report


def _blank() -> Context:
    return Context("", "", "", "", None)


def _unreadable(
    repo: Path, expected: Context, redirects: Mapping[str, str], error: str,
) -> dict[str, Any]:
    finding = {
        "kind": "redirect_unreadable",
        "variable": _cause(repo, "git_dir_redirect", expected.git_dir, redirects),
        "expected": expected.git_dir,
        "effective": "",
        "head_matches": None,
    }
    return _assemble(repo, expected, _blank(), redirects, _one_line_error(error), None, [finding])


def build_report(repo: Path, env: Mapping[str, str]) -> dict[str, Any]:
    assert isinstance(repo, Path)
    assert isinstance(env, Mapping)
    repo = repo.resolve(strict=True)
    if not repo.is_dir():
        raise ValueError(f"not a directory: {repo}")
    redirects = _redirects(env)
    _check_config_count(redirects)
    expected = _probe(repo, {})
    if not redirects:
        return _assemble(repo, expected, expected, redirects, "", True, [])
    try:
        effective = _probe(repo, redirects)
    except ValueError as exc:
        return _unreadable(repo, expected, redirects, str(exc))
    matches = expected.head == effective.head
    return _assemble(repo, expected, effective, redirects, "", matches, _findings(repo, expected, effective, redirects, matches))


def _env_item(raw: str) -> tuple[str, str]:
    key, sep, value = raw.partition("=")
    if not sep or NAME.fullmatch(key) is None or len(value) > MAX_VALUE or "\n" in value or "\x00" in value:
        raise argparse.ArgumentTypeError("expected NAME=VALUE with a single-line value of at most 4096 characters")
    return key, value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.git_context_redirect",
        description=(
            "Flag inherited Git variables that send a seat to a different worktree or index, "
            "including when HEAD still matches."
        ),
        epilog=(
            "Compares a sanitized probe of --repo with a probe that keeps inherited redirect "
            "variables. Paths are resolved as Git would with the seat checkout as the current "
            "directory. Exit: 0 no redirect, 1 redirect with --strict, 2 cannot inspect."
        ),
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="seat checkout (default: current directory)")
    parser.add_argument("--env-file", type=Path, help="inspect this KEY=VALUE file instead of the process environment")
    parser.add_argument("--env", action="append", type=_env_item, default=[], metavar="NAME=VALUE",
                        help="overlay one inherited variable; repeatable")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a redirect is flagged")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _env_pair(line: str) -> tuple[str, str]:
    key, sep, value = line.partition("=")
    if not sep or NAME.fullmatch(key) is None or len(value) > MAX_VALUE or "\x00" in value:
        raise ValueError("env file lines must be NAME=VALUE")
    return key, value


def _read_env_file(path: Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("env file must be a regular file")
    if path.stat().st_size > MAX_ENV_BYTES:
        raise ValueError("env file exceeds the size limit")
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) > MAX_ENV_LINES:
        raise ValueError("env file exceeds the line limit")
    env: dict[str, str] = {}
    for line in lines:
        if not line:
            continue
        key, value = _env_pair(line)
        if key in env:
            raise ValueError(f"duplicate env entry: {key}")
        env[key] = value
    return env


def _selected_env(args: argparse.Namespace) -> dict[str, str]:
    env = dict(os.environ) if args.env_file is None else _read_env_file(args.env_file)
    for key, value in args.env:
        env[key] = value
    return env


def _head_word(value: bool | None) -> str:
    if value is True:
        return "match"
    if value is False:
        return "differ"
    return "unknown"


def format_text(report: Mapping[str, Any]) -> str:
    assert report.get("schema") == SCHEMA
    word = _head_word(report["head_matches"])
    status = "ok" if report["ok"] else "redirect"
    note = " even though HEAD matches" if report["head_matches"] is True and not report["ok"] else ""
    lines = [f"{status}: repo={report['repo']} head={word} findings={len(report['findings'])}{note}"]
    if report["error"]:
        lines.append(f"error: {report['error']}")
    for finding in report["findings"]:
        lines.append(
            f"{finding['kind']}: {finding['variable']} "
            f"expected={finding['expected']} effective={finding['effective']} head={word}"
        )
    return "\n".join(lines)


def _emit(out: Path | None, json_mode: bool, report: Mapping[str, Any]) -> None:
    rendered = canon(report) if json_mode else format_text(report)
    if out is None:
        print(rendered, flush=True)
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(rendered + "\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, _selected_env(args))
        _emit(args.out, args.json, report)
        return int(args.strict and not report["ok"])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(_one_line_error(str(exc)))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_git(cwd: Path, *args: str) -> str:
    return run_git(args, cwd=cwd, timeout=2).stdout.decode("utf-8", "replace")


def _dst_commit(repo: Path, name: str, text: str) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _dst_git(repo, "init", "-q", "--template=", str(repo))
    (repo / name).write_text(text, encoding="utf-8")
    _dst_git(repo, "add", name)
    _dst_git(repo, "commit", "-q", "-m", name)
    return _dst_git(repo, "rev-parse", "HEAD").strip()


def _kinds(report: Mapping[str, Any]) -> list[str]:
    return [row["kind"] for row in report["findings"]]


def _dst_same_head(repo: Path, linked: Path, linked_git: str, head: str) -> None:
    clean = build_report(repo, {})
    assert clean["ok"] and clean["head_matches"] is True and clean["expected"]["head"] == head
    assert clean["effective"] == clean["expected"] and not clean["inherited"] and clean["error"] == ""
    same = build_report(repo, {
        "GIT_DIR": clean["expected"]["git_dir"],
        "GIT_WORK_TREE": str(repo),
        "GIT_INDEX_FILE": ".git/index",
    })
    assert same["ok"] and same["head_matches"] is True and not same["findings"]
    indexed = build_report(repo, {"GIT_INDEX_FILE": str(repo.parent / "other.index")})
    assert indexed["head_matches"] is True and _kinds(indexed) == ["index_redirect"]
    assert indexed["findings"][0]["variable"] == "GIT_INDEX_FILE"
    assert indexed["expected"]["head"] == indexed["effective"]["head"] == head
    worked = build_report(repo, {"GIT_WORK_TREE": str(linked)})
    assert worked["head_matches"] is True and _kinds(worked) == ["worktree_redirect"]
    assert worked["findings"][0]["variable"] == "GIT_WORK_TREE"
    foreign = build_report(repo, {"GIT_DIR": linked_git})
    assert foreign["head_matches"] is True and _kinds(foreign) == ["index_redirect", "git_dir_redirect"]
    assert foreign["findings"][0]["variable"] == "GIT_DIR"
    both = build_report(repo, {"GIT_DIR": linked_git, "GIT_WORK_TREE": str(linked)})
    assert both["head_matches"] is True
    assert _kinds(both) == ["worktree_redirect", "index_redirect", "git_dir_redirect"]
    assert build_report(repo, {"GIT_CONFIG_COUNT": "0"})["ok"]


def _dst_other(root: Path, repo: Path) -> None:
    empty = root / "empty"
    empty.mkdir()
    _dst_git(empty, "init", "-q", "--template=", str(empty))
    unborn = build_report(empty, {})
    assert unborn["ok"] and unborn["expected"]["head"] is None and unborn["head_matches"] is True
    elsewhere = root / "elsewhere"
    elsewhere.mkdir()
    configured = build_report(repo, {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.worktree",
        "GIT_CONFIG_VALUE_0": str(elsewhere),
    })
    if configured["expected"]["work_tree"] != configured["effective"]["work_tree"]:
        assert not configured["ok"] and configured["head_matches"] is True
        assert "worktree_redirect" in _kinds(configured)
    else:
        assert configured["ok"] and configured["head_matches"] is True
    other = root / "other repo"
    _dst_commit(other, "other.txt", "two\n")
    split = build_report(other, {"GIT_DIR": str(repo / ".git"), "GIT_WORK_TREE": str(repo)})
    assert split["head_matches"] is False and not split["ok"]
    assert {"worktree_redirect", "index_redirect", "git_dir_redirect"} <= set(_kinds(split))
    broken = build_report(repo, {"GIT_COMMON_DIR": str(root / "missing-common")})
    assert not broken["ok"] and broken["head_matches"] is None and broken["error"]
    assert _kinds(broken) == ["redirect_unreadable"] and broken["findings"][0]["variable"] == "GIT_COMMON_DIR"
    try:
        build_report(repo, {"GIT_CONFIG_COUNT": "nope"})
    except ValueError as exc:
        assert "GIT_CONFIG_COUNT" in str(exc)
    else:
        raise AssertionError("malformed GIT_CONFIG_COUNT must fail")


def _dst_cli(root: Path, repo: Path) -> None:
    code, text, err = _capture(("--help",))
    assert code == 0 and err == ""
    assert all(flag in text for flag in ("--json", "--strict", "--out", "--repo", "--env-file", "--env"))
    env_file = root / "seat.env"
    env_file.write_text(f"GIT_INDEX_FILE={root / 'other.index'}\n\n", encoding="utf-8")
    out = root / "nested" / "report.json"
    code, text, err = _capture(("--repo", str(repo), "--env-file", str(env_file), "--strict", "--json", "--out", str(out)))
    assert code == 1 and text == "" and err == ""
    written = out.read_text(encoding="utf-8")
    report = json.loads(written)
    assert written == canon(report) + "\n" and report["head_matches"] is True and not report["ok"]
    code, text, err = _capture(("--repo", str(repo), "--env-file", str(env_file)))
    assert code == 0 and err == "" and "index_redirect" in text and "even though HEAD matches" in text
    empty = root / "empty.env"
    empty.write_text("\n", encoding="utf-8")
    code, text, err = _capture(("--repo", str(repo), "--env-file", str(empty), "--strict", "--json"))
    assert code == 0 and err == "" and json.loads(text)["ok"] is True and text == canon(json.loads(text)) + "\n"
    code, text, err = _capture(("--repo", str(root / "absent"), "--env-file", str(empty), "--json"))
    assert code == 2 and text == "" and "error:" in err
    code, text, err = _capture(("--env", "GIT_INDEX_FILE"))
    assert code == 2 and text == "" and "error:" in err
    code, text, err = _capture(("--repo", str(repo), "--env-file", str(empty), "--out", str(repo)))
    assert code == 2 and text == "" and "error:" in err
    link = root / "link.env"
    link.symlink_to(empty)
    code, text, err = _capture(("--repo", str(repo), "--env-file", str(link)))
    assert code == 2 and "regular file" in err
    huge = root / "huge.env"
    huge.write_text("".join(f"K{index}=v\n" for index in range(MAX_ENV_LINES + 1)), encoding="utf-8")
    code, text, err = _capture(("--repo", str(repo), "--env-file", str(huge)))
    assert code == 2 and "line limit" in err


def _dst_timeout(original: Any, args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
    env = kwargs.get("env") or {}
    if "GIT_INDEX_FILE" in env:
        raise subprocess.TimeoutExpired(["git"], 1)
    return original(args, **kwargs)


def _dst_faults(repo: Path) -> None:
    env_file = repo.parent / "fault.env"
    env_file.write_text(f"GIT_INDEX_FILE={repo.parent / 'x.index'}\n", encoding="utf-8")
    original = run_git
    with patch(f"{__name__}.run_git", side_effect=partial(_dst_timeout, original)):
        report = build_report(repo, {"GIT_INDEX_FILE": str(repo.parent / "x.index")})
        code, text, err = _capture(("--repo", str(repo), "--env-file", str(env_file), "--strict", "--json"))
    assert report["head_matches"] is None and _kinds(report) == ["redirect_unreadable"]
    assert "timed out" in report["error"] and code == 1 and err == "" and json.loads(text)["ok"] is False
    bad = subprocess.CompletedProcess(["git"], 0, stdout=b"relative\n", stderr=b"")
    with patch(f"{__name__}._git", return_value=bad):
        code, text, err = _capture(("--repo", str(repo), "--env-file", str(env_file), "--json"))
    assert code == 2 and text == "" and "error:" in err
    with patch(f"{__name__}.run_git", side_effect=FileNotFoundError("git missing")):
        code, text, err = _capture(("--repo", str(repo), "--env-file", str(env_file)))
    assert code == 2 and text == "" and "unavailable" in err


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    repo = root / "seat repo"
    head = _dst_commit(repo, "tracked.txt", "one\n")
    linked = root / "linked"
    _dst_git(repo, "worktree", "add", "-q", "--detach", str(linked))
    linked_git = _dst_git(linked, "rev-parse", "--absolute-git-dir").strip()
    assert OID.fullmatch(head) and linked_git
    _dst_same_head(repo, linked, linked_git, head)
    _dst_other(root, repo)
    _dst_cli(root, repo)
    _dst_faults(repo)
    bare = root / "bare.git"
    _dst_git(root, "init", "-q", "--bare", "--template=", str(bare))
    code, text, err = _capture(("--repo", str(bare), "--env", "GIT_DIR=" + str(bare)))
    assert code == 2 and text == "" and "error:" in err
    args = build_parser().parse_args(())
    assert args.repo == Path(".") and args.env_file is None and args.out is None
    assert args.env == [] and not args.strict and not args.json


if __name__ == "__main__":
    raise SystemExit(main())
