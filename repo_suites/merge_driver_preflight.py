from __future__ import annotations

import argparse
import errno
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, run_git

MAX_PATHS = 200_000
MAX_LIST_BYTES = 64 << 20
MAX_CONFIG_ENTRIES = 4096
MAX_SOURCE_CHARS = 256
MAX_REPORT_LIMIT = 10_000
DEFAULT_LIMIT = 200
GIT_TIMEOUT = 60.0
SCOPES = ("effective", "repo")
BUILTIN_DRIVERS = frozenset((b"text", b"binary", b"union"))
READ_ONLY_COMMANDS = frozenset(("rev-parse", "ls-files", "ls-tree", "check-attr", "config"))
_OID_RE = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_REGULAR_MODES = frozenset((b"100644", b"100755"))
_SAFETY_ENV = {
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "LC_ALL": "C",
}
Commands = dict[bytes, bytes | None]


def _environment(scope: str) -> dict[str, str]:
    assert scope in SCOPES
    if scope == "repo":
        env = git_env(SEED_NAME, SEED_EMAIL)
    else:
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("GIT_") or key.startswith("GIT_CONFIG")
        }
    env.update(_SAFETY_ENV)
    return env


def _git(
    root: Path, env: Mapping[str, str], args: Sequence[str], *,
    data: bytes | None = None, allowed: tuple[int, ...] = (0,),
) -> tuple[int, bytes]:
    assert args and args[0] in READ_ONLY_COMMANDS and 0 in allowed
    try:
        proc = run_git(args, cwd=root, env=env, data=data, timeout=GIT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out") from None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise RuntimeError(f"could not run git {args[0]}") from None
    if proc.returncode not in allowed:
        raise RuntimeError(f"git {args[0]} failed ({proc.returncode})")
    if len(proc.stdout) > MAX_LIST_BYTES:
        raise RuntimeError(f"git {args[0]} output is too large")
    return proc.returncode, proc.stdout


def _snapshot(repo: Path, env: Mapping[str, str]) -> tuple[Path, str | None]:
    _, top = _git(repo, env, ("rev-parse", "--show-toplevel"))
    text = top.removesuffix(b"\n")
    root = Path(os.fsdecode(text))
    if not text or b"\0" in text or b"\n" in text or not root.is_absolute():
        raise RuntimeError("could not resolve the repository root")
    code, raw = _git(root, env, ("rev-parse", "--verify", "-q", "HEAD^{commit}"), allowed=(0, 1))
    if code:
        return root, None
    head = raw.strip()
    if not _OID_RE.fullmatch(head):
        raise RuntimeError("could not resolve HEAD")
    return root, head.decode("ascii")


def _resolve_tree(root: Path, env: Mapping[str, str], source: str | None) -> str | None:
    if source is None:
        return None
    if not source or source.startswith("-") or len(source) > MAX_SOURCE_CHARS or any(
        ord(char) < 32 or ord(char) == 127 for char in source
    ):
        raise ValueError("--source must name a commit or tree")
    args = ("rev-parse", "--verify", "-q", "--end-of-options", source + "^{tree}")
    code, raw = _git(root, env, args, allowed=(0, 1))
    if code:
        raise ValueError("--source does not name a commit or tree")
    oid = raw.strip()
    if not _OID_RE.fullmatch(oid):
        raise RuntimeError("could not resolve --source")
    return oid.decode("ascii")


def _listing(root: Path, env: Mapping[str, str], tree: str | None) -> tuple[list[bytes], int]:
    if tree is None:
        _, raw = _git(root, env, ("ls-files", "-s", "-z"))
    else:
        _, raw = _git(root, env, ("ls-tree", "-rz", "--full-tree", tree))
    records = raw.split(b"\0")
    if records[-1] or len(records) > 3 * MAX_PATHS + 1:
        raise RuntimeError("unexpected or oversized tracked path listing")
    regular: dict[bytes, bool] = {}
    for record in records[:-1]:
        meta, separator, path = record.partition(b"\t")
        fields = meta.split(b" ")
        if not separator or not path or len(fields) != 3:
            raise RuntimeError("unexpected tracked path listing")
        regular[path] = regular.get(path, False) or fields[0] in _REGULAR_MODES
    if len(regular) > MAX_PATHS:
        raise RuntimeError(f"more than {MAX_PATHS} tracked paths")
    selected = sorted(path for path, is_regular in regular.items() if is_regular)
    return selected, len(regular) - len(selected)


def _attributes(
    root: Path, env: Mapping[str, str], paths: Sequence[bytes], tree: str | None
) -> list[bytes]:
    if not paths:
        return []
    source = ("--source", tree) if tree is not None else ()
    args = ("check-attr", *source, "-z", "--stdin", "merge")
    _, raw = _git(root, env, args, data=b"\0".join(paths) + b"\0")
    fields = raw.split(b"\0")
    if len(fields) != 3 * len(paths) + 1 or fields[-1]:
        raise RuntimeError("unexpected git check-attr output")
    values: list[bytes] = []
    for index, path in enumerate(paths):
        name, attribute, value = fields[3 * index:3 * index + 3]
        if name != path or attribute != b"merge":
            raise RuntimeError("unexpected git check-attr output")
        values.append(value)
    assert len(values) == len(paths)
    return values


def _config(root: Path, env: Mapping[str, str]) -> tuple[bytes | None, Commands, list[str]]:
    code, raw = _git(root, env, ("config", "-z", "--get-regexp", r"^merge\."), allowed=(0, 1))
    entries = raw.split(b"\0")
    if entries[-1] or len(entries) > MAX_CONFIG_ENTRIES + 1 or (code and raw):
        raise RuntimeError("unexpected git config output")
    default: bytes | None = None
    default_valueless = False
    commands: Commands = {}
    for entry in entries[:-1]:
        key, newline, value = entry.partition(b"\n")
        if key == b"merge.default":
            default, default_valueless = (value, False) if newline else (None, True)
            continue
        head, _, variable = key.rpartition(b".")
        if not head.startswith(b"merge."):
            continue
        name = head.removeprefix(b"merge.")
        if variable == b"driver":
            commands[name] = value if newline else b""
        else:
            commands.setdefault(name, None)
    errors = ["merge.default has no value"] if default_valueless else []
    return default, commands, errors


def _selected(value: bytes, default: bytes | None) -> tuple[bytes, str] | None:
    if value in (b"set", b"unset"):
        return None
    if value == b"unspecified":
        return None if default is None else (default, "merge.default")
    return value, "attribute"


def _driver_status(name: bytes, commands: Commands) -> str | None:
    if name in BUILTIN_DRIVERS:
        return None
    if name not in commands:
        return "undefined"
    command = commands[name]
    if command is None:
        return "missing_command"
    return None if command.strip() else "empty_command"


def _show(raw: bytes) -> str:
    return raw.decode("utf-8", "backslashreplace")


def _findings(
    paths: Sequence[bytes], values: Sequence[bytes], default: bytes | None, commands: Commands
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    findings: list[dict[str, str]] = []
    counts: dict[tuple[bytes, str], int] = {}
    for path, value in zip(paths, values, strict=True):
        selected = _selected(value, default)
        if selected is None:
            continue
        name, via = selected
        status = _driver_status(name, commands)
        if status is None:
            continue
        counts[(name, status)] = counts.get((name, status), 0) + 1
        findings.append({"path": _show(path), "driver": _show(name), "status": status, "via": via})
    drivers = [
        {"driver": _show(name), "status": status, "paths": count}
        for (name, status), count in sorted(counts.items())
    ]
    assert sum(counts.values()) == len(findings) and len(drivers) == len(counts)
    return findings, drivers


def build_report(
    repo: Path, *, source: str | None = None, scope: str = "effective", limit: int = DEFAULT_LIMIT
) -> dict[str, Any]:
    if not isinstance(repo, Path):
        raise ValueError("repository must be a path")
    if scope not in SCOPES:
        raise ValueError(f"config scope must be one of {', '.join(SCOPES)}")
    if not 1 <= limit <= MAX_REPORT_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_REPORT_LIMIT}")
    env = _environment(scope)
    root, head = _snapshot(repo, env)
    tree = _resolve_tree(root, env, source)
    paths, skipped = _listing(root, env, tree)
    values = _attributes(root, env, paths, tree)
    default, commands, errors = _config(root, env)
    findings, drivers = _findings(paths, values, default, commands)
    return {
        "repo": str(root),
        "head": head,
        "source_tree": tree,
        "config_scope": scope,
        "checked_paths": len(paths),
        "skipped_paths": skipped,
        "default_driver": None if default is None else _show(default),
        "config_errors": errors,
        "drivers": drivers,
        "finding_count": len(findings),
        "findings": findings[:limit],
        "truncated": len(findings) > limit,
        "ok": not findings and not errors,
    }


def _limit(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer") from None
    if not 1 <= value <= MAX_REPORT_LIMIT:
        raise argparse.ArgumentTypeError(f"expected 1 to {MAX_REPORT_LIMIT}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.merge_driver_preflight",
        description="Report tracked regular files whose effective merge attribute selects a custom "
                    "merge driver without a usable command. Never runs a merge or a driver.",
        epilog="undefined: no merge.<name> config (Git falls back to a text merge); missing_command: "
               "merge.<name> exists without driver (Git stops the merge); empty_command: driver is blank. "
               "Built-in drivers text, binary and union are excluded.",
    )
    parser.add_argument(
        "--repo", type=Path, default=Path("."),
        help="worktree or directory inside it (default: current directory)",
    )
    parser.add_argument(
        "--source", metavar="TREE-ISH",
        help="list paths and read .gitattributes from this commit or tree instead of the index and worktree",
    )
    parser.add_argument(
        "--config-scope", choices=SCOPES, default="effective",
        help="effective: all Git config the user sees; repo: repository config only",
    )
    parser.add_argument(
        "--limit", type=_limit, default=DEFAULT_LIMIT,
        help=f"maximum findings to list (1 to {MAX_REPORT_LIMIT}, default {DEFAULT_LIMIT})",
    )
    parser.add_argument("--json", action="store_true", help="print canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any finding or config error exists")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _text_report(report: dict[str, Any]) -> str:
    where = "worktree" if report["source_tree"] is None else f"tree {report['source_tree']}"
    lines = [
        f"merge driver preflight: {report['finding_count']} finding(s) in {report['checked_paths']} "
        f"regular tracked path(s), {report['skipped_paths']} non-regular skipped",
        f"config scope {report['config_scope']}, attributes from {where}",
    ]
    lines.extend(f"error\t{error}" for error in report["config_errors"])
    lines.extend(f"driver\t{row['status']}\t{row['driver']}\t{row['paths']}" for row in report["drivers"])
    lines.extend(
        f"{row['status']}\t{row['driver']}\t{row['via']}\t{json.dumps(row['path'], ensure_ascii=False)}"
        for row in report["findings"]
    )
    if report["truncated"]:
        lines.append(f"... {report['finding_count'] - len(report['findings'])} more")
    return "\n".join(lines)


def _write_report(out: Path, payload: str) -> None:
    target = out.parent.resolve() / out.name
    if not out.name or ".git" in target.parts or target.is_symlink() or (
        target.exists() and not target.is_file()
    ):
        raise ValueError("--out must name a regular report file outside Git metadata")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        staged = Path(temporary) / "report"
        staged.write_text(payload, encoding="utf-8", newline="\n")
        staged.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, source=args.source, scope=args.config_scope, limit=args.limit)
        payload = (canon(report) if args.json else _text_report(report)) + "\n"
        if args.out is not None:
            _write_report(args.out, payload)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(payload)
    return int(args.strict and not report["ok"])


_DST_SENTINEL = "SECRET-SENTINEL-5c0e2a91"
_DST_ATTRIBUTES = (
    "*.good merge=good", "*.nocmd merge=nocmd", "*.blank merge=blank", "*.ghost merge=ghost",
    "*.dot merge=dotted.name", "*.dotbad merge=dotted.bad", "*.case merge=case", "*.text merge=text",
    "*.bin merge=binary", "*.union merge=union", "*.set merge", "*.unset -merge", "*.global merge=globaldrv",
)
_DST_CONFIG = (
    ("merge.good.driver", "touch EXEC SENT %O %A %B"), ("merge.nocmd.name", "SENT"),
    ("merge.nocmd.recursive", "binary"), ("merge.blank.driver", "   "),
    ("merge.dotted.name.driver", "touch EXEC SENT"), ("merge.dotted.bad.name", "SENT"),
    ("merge.Case.driver", "touch EXEC SENT"), ("merge.union.name", "SENT"),
    ("merge.tool", "SENT"), ("merge.conflictStyle", "diff3"),
)
_DST_FILES = (
    "a.good", "a.nocmd", "a.blank", "a.ghost", "nested/dir/x.ghost", "sp ace.ghost", "tab\tname.ghost",
    "new\nline.ghost", "a.dot", "a.dotbad", "a.case", "a.text", "a.bin", "a.union", "a.set", "a.unset",
    "a.global", "a.info", "plain.txt",
)
_GHOST = ("ghost", "undefined", "attribute")
_DST_BASE = {
    "a.nocmd": ("nocmd", "missing_command", "attribute"),
    "a.blank": ("blank", "empty_command", "attribute"),
    "a.ghost": _GHOST, "nested/dir/x.ghost": _GHOST, "sp ace.ghost": _GHOST,
    "tab\tname.ghost": _GHOST, "new\nline.ghost": _GHOST, "\\xff.ghost": _GHOST,
    "a.dotbad": ("dotted.bad", "missing_command", "attribute"),
    "a.case": ("case", "undefined", "attribute"),
    "a.info": ("nocmd", "missing_command", "attribute"),
}
_DST_WORKTREE = {"staged.ghost": _GHOST, "a.dot": _GHOST}
_DST_REPO_ONLY = {"a.global": ("globaldrv", "undefined", "attribute")}
_DST_FAULT_MODES = ("exit", "garbage", "timeout", "missing")


def _dst_fixture(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    run_git(["init", "-q", "-b", "main"], cwd=repo)
    executed = str(root / "EXECUTED")
    for key, value in _DST_CONFIG:
        run_git(["config", key, value.replace("SENT", _DST_SENTINEL).replace("EXEC", executed)], cwd=repo)
    (repo / ".gitattributes").write_text("\n".join(_DST_ATTRIBUTES) + "\n")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("*.info merge=nocmd\n")
    for name in _DST_FILES:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(_DST_SENTINEL + "\n")
    with open(os.path.join(os.fsencode(repo), b"\xff.ghost"), "wb") as stream:
        stream.write(b"x\n")
    (repo / "link.ghost").symlink_to("a.good")
    run_git(["add", "-A"], cwd=repo)
    run_git(["update-index", "--add", "--cacheinfo", "160000," + "a" * 40 + ",sub.ghost"], cwd=repo)
    run_git(["commit", "-q", "-m", "dst"], cwd=repo)
    (repo / "staged.ghost").write_text("s\n")
    run_git(["add", "staged.ghost"], cwd=repo)
    (repo / "untracked.ghost").write_text("u\n")
    with (repo / ".gitattributes").open("a") as stream:
        stream.write("*.dot merge=ghost\n")
    home = root / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[merge "globaldrv"]\n\tdriver = touch {executed} {_DST_SENTINEL}\n')
    return repo


def _dst_rows(report: dict[str, Any]) -> dict[str, tuple[str, str, str]]:
    rows = {row["path"]: (row["driver"], row["status"], row["via"]) for row in report["findings"]}
    assert len(rows) == len(report["findings"]) == report["finding_count"]
    counts: dict[tuple[str, str], int] = {}
    for driver, status, _ in rows.values():
        counts[(driver, status)] = counts.get((driver, status), 0) + 1
    assert {(row["driver"], row["status"]): row["paths"] for row in report["drivers"]} == counts
    assert report["ok"] is (not rows and not report["config_errors"])
    return rows


def _dst_reports(repo: Path) -> None:
    report = build_report(repo, scope="repo")
    assert _dst_rows(report) == {**_DST_BASE, **_DST_WORKTREE, **_DST_REPO_ONLY}
    assert report == build_report(repo / "nested" / "dir", scope="repo")
    assert (report["checked_paths"], report["skipped_paths"]) == (len(_DST_FILES) + 3, 2)
    assert report["head"] is not None and report["source_tree"] is None
    assert report["default_driver"] is None and not report["truncated"]
    assert _dst_rows(build_report(repo)) == {**_DST_BASE, **_DST_WORKTREE}
    tree = build_report(repo, source="HEAD", scope="repo")
    assert _dst_rows(tree) == {**_DST_BASE, **_DST_REPO_ONLY}
    assert tree == build_report(repo, source="main", scope="repo") and tree["head"] == report["head"]
    assert (tree["checked_paths"], tree["skipped_paths"]) == (len(_DST_FILES) + 2, 2)
    assert _OID_RE.fullmatch(str(tree["source_tree"]).encode())
    extra = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "merge.default", "GIT_CONFIG_VALUE_0": "ghost"}
    with patch.dict(os.environ, extra):
        defaulted = build_report(repo)
        assert _dst_rows(build_report(repo, scope="repo")) == _dst_rows(report)
    fallback = ("ghost", "undefined", "merge.default")
    want = {**_DST_BASE, **_DST_WORKTREE, ".gitattributes": fallback, "plain.txt": fallback}
    assert _dst_rows(defaulted) == want and defaulted["default_driver"] == "ghost"
    short = build_report(repo, scope="repo", limit=3)
    assert short["findings"] == report["findings"][:3] and short["truncated"] is True
    assert short["finding_count"] == report["finding_count"] and short["drivers"] == report["drivers"]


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
    args = ("--repo", str(repo), "--config-scope", "repo")
    want = build_report(repo, scope="repo")
    code, out, err = _dst_cli(seen, *args, "--json")
    assert (code, err) == (0, "") and out == canon(want) + "\n"
    assert _dst_cli(seen, *args, "--json", "--strict") == (1, out, "")
    code, text, err = _dst_cli(seen, *args)
    assert (code, err) == (0, "") and not text.startswith("{") and '"new\\nline.ghost"' in text
    assert all(row["status"] in text and row["driver"] in text for row in want["findings"])
    for flags, sink in ((("--json",), root / "out" / "r.json"), ((), root / "r.txt")):
        shown = _dst_cli(seen, *args, *flags, "--out", str(sink))
        assert shown[0] == 0 and sink.read_text(encoding="utf-8") == shown[1]
    code, out, err = _dst_cli(seen, *args, "--json", "--limit", "2")
    parsed = json.loads(out)
    assert code == 0 and parsed["truncated"] and len(parsed["findings"]) == 2
    assert "more" in _dst_cli(seen, *args, "--limit", "2")[1]
    code, out, err = _dst_cli(seen, "--repo", str(repo), "--source", "HEAD", "--json")
    assert (code, out, err) == (0, canon(build_report(repo, source="HEAD")) + "\n", "")
    clean = root / "clean"
    clean.mkdir()
    run_git(["init", "-q"], cwd=clean)
    (clean / ".gitattributes").write_text("*.txt merge=union\n*.bin -merge\n")
    (clean / "a.txt").write_text("a\n")
    run_git(["add", "-A"], cwd=clean)
    code, out, err = _dst_cli(seen, "--repo", str(clean), "--strict", "--json")
    assert (code, err) == (0, "") and json.loads(out)["ok"] and json.loads(out)["head"] is None
    code, out, err = _dst_cli(seen, "--help")
    flags = ("--repo", "--source", "--config-scope", "--limit", "--json", "--strict", "--out")
    assert (code, err) == (0, "") and all(flag in out for flag in flags)


def _dst_failures(root: Path, repo: Path, seen: list[str]) -> None:
    run_git(["init", "-q", "--bare", str(root / "bare")], cwd=root)
    base = ["--repo", str(repo)]
    runs = [base + ["--source", value] for value in ("-x", "", "no-such-ref", "HEAD:a.good")]
    runs += [base + ["--limit", value] for value in ("0", str(MAX_REPORT_LIMIT + 1), "x")]
    runs += [base + ["--config-scope", "global"], base + ["--out"], ["--bogus"]]
    runs += [["--repo", str(root / name)] for name in ("nope", "bare")]
    runs += [base + ["--out", str(repo / ".git" / "r.json")], base + ["--out", str(root)]]
    for argv in runs:
        code, out, err = _dst_cli(seen, *argv)
        assert code == 2 and out == "" and "error" in err, argv
    assert not (repo / ".git" / "r.json").exists()


def _dst_fault_run(
    repo: Path, seen: list[str], real: Callable[..., Any], command: str, mode: str
) -> tuple[int, str, str]:
    payload = _DST_SENTINEL.encode()

    def faulty(args: Sequence[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        if args[0] != command:
            return real(args, **options)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(["git"], GIT_TIMEOUT)
        if mode == "missing":
            raise FileNotFoundError(errno.ENOENT, _DST_SENTINEL)
        return subprocess.CompletedProcess(["git"], 128 if mode == "exit" else 0, payload, payload)

    source = ("--source", "HEAD") if command == "ls-tree" else ()
    with patch.object(sys.modules[__name__], "run_git", faulty):
        return _dst_cli(seen, "--repo", str(repo), *source, "--json")


def _dst_faults(repo: Path, seen: list[str]) -> None:
    rng = random.Random(9173)
    real = run_git
    calls: list[str] = []

    def recording(args: Sequence[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(args[0])
        return real(args, **options)

    with patch.object(sys.modules[__name__], "run_git", recording):
        build_report(repo, source="HEAD")
        build_report(repo)
    assert set(calls) == READ_ONLY_COMMANDS and "merge" not in calls
    for command in sorted(READ_ONLY_COMMANDS):
        for mode in rng.sample(_DST_FAULT_MODES, len(_DST_FAULT_MODES)):
            code, out, err = _dst_fault_run(repo, seen, real, command, mode)
            assert code == 2 and not out and "error:" in err, (command, mode)


def _dst_state(repo: Path) -> list[bytes]:
    commands = (
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
        ["ls-files", "-s", "-z"],
        ["rev-parse", "HEAD"],
        ["config", "--local", "--list", "-z"],
    )
    return [run_git(args, cwd=repo).stdout for args in commands]


def _dst_run(root: Path) -> None:
    seen: list[str] = []
    repo = _dst_fixture(root)
    before = _dst_state(repo)
    _dst_reports(repo)
    _dst_cli_checks(root, repo, seen)
    _dst_failures(root, repo, seen)
    _dst_faults(repo, seen)
    assert _dst_state(repo) == before
    assert not (root / "EXECUTED").exists()
    assert all(_DST_SENTINEL not in text for text in seen)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        base = Path(temporary)
        environ = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environ.update(
            HOME=str(base / "home"), XDG_CONFIG_HOME=str(base / "home" / ".config"), GIT_CONFIG_NOSYSTEM="1"
        )
        with patch.dict(os.environ, environ, clear=True):
            _dst_run(base)


if __name__ == "__main__":
    raise SystemExit(main())
