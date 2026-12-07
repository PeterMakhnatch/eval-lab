from __future__ import annotations

import argparse
import io
import json
import os
import random
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, normalize_claim, run_git

MAX_DELIVERABLES = 256
MAX_PATHS = 4096
MAX_DEPTH = 256
GIT_TIMEOUT = 30.0
STATUSES = ("ignored", "addable", "tracked", "missing", "nothing_to_add", "beyond_symlink")
SOURCE_KINDS = ("gitignore", "info_exclude", "excludes_file")
_BASE_CONFIG = ("-c", "core.fsmonitor=false")
_Proc = subprocess.CompletedProcess[bytes]


@dataclass(frozen=True)
class _Repo:
    root: Path
    env: Mapping[str, str]
    config: tuple[str, ...]
    excludes_file: str | None
    excludes_path: Path | None
    info_exclude: Path


def _environment() -> dict[str, str]:
    env = git_env(SEED_NAME, SEED_EMAIL)
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0")
    return env


def _git(
    cwd: Path, env: Mapping[str, str], config: Sequence[str], args: Sequence[str],
    *, data: bytes | None = None, accept: tuple[int, ...] = (0,),
) -> tuple[int, bytes]:
    assert args and accept
    try:
        proc = run_git([*config, *args], cwd=cwd, env=env, data=data, timeout=GIT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out") from None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise RuntimeError(f"could not run git {args[0]}") from None
    if proc.returncode not in accept:
        raise RuntimeError(f"git {args[0]} failed ({proc.returncode})")
    return proc.returncode, proc.stdout


def _show(raw: bytes) -> str:
    return raw.decode("utf-8", "backslashreplace")


def _open_repo(repo: Path, excludes_file: Path | None) -> _Repo:
    if not isinstance(repo, Path) or not repo.is_dir():
        raise ValueError("repository must be an existing directory")
    env = _environment()
    probe = ("rev-parse", "--show-toplevel", "--git-path", "info/exclude")
    code, raw = _git(repo, env, _BASE_CONFIG, probe, accept=(0, 128))
    lines = raw.split(b"\n")
    if code or len(lines) != 3 or lines[2] or b"\0" in raw or not os.path.isabs(lines[0]):
        raise RuntimeError("could not resolve a Git worktree")
    root = Path(os.fsdecode(lines[0]))
    info_exclude = (repo / os.fsdecode(lines[1])).resolve()
    if excludes_file is not None:
        if not excludes_file.is_file():
            raise ValueError("excludes file must be an existing file")
        chosen = str(excludes_file.resolve())
    else:
        lookup = ("config", "--local", "--includes", "--type=path", "--get", "core.excludesFile")
        code, raw = _git(root, env, _BASE_CONFIG, lookup, accept=(0, 1))
        chosen = os.fsdecode(raw.removesuffix(b"\n")) if code == 0 else ""
    if not chosen:
        return _Repo(root, env, _BASE_CONFIG, None, None, info_exclude)
    config = (*_BASE_CONFIG, "-c", f"core.excludesFile={chosen}")
    return _Repo(root, env, config, chosen, (root / chosen).resolve(), info_exclude)


def _normalize(deliverables: Sequence[str]) -> list[bytes]:
    if isinstance(deliverables, (str, bytes)) or not 0 < len(deliverables) <= MAX_DELIVERABLES:
        raise ValueError(f"expected 1 to {MAX_DELIVERABLES} deliverable paths")
    selected: set[bytes] = set()
    for raw in deliverables:
        path = normalize_claim(raw)
        if path is None or any(part.casefold() == ".git" for part in path.split("/")):
            raise ValueError(f"expected a repository-relative deliverable path, got {raw!r}")
        selected.add(os.fsencode(path.removesuffix("/")))
    return sorted(selected)


def _beyond_symlink(root: Path, name: bytes) -> bool:
    parents = os.fsdecode(name).split("/")[:-1]
    assert len(parents) <= MAX_DEPTH
    current = root
    for part in parents:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except OSError:
            return False
        if not stat.S_ISDIR(mode):
            return stat.S_ISLNK(mode)
    return False


def _list_files(repo: _Repo, selected: Sequence[bytes]) -> tuple[set[bytes], set[bytes]]:
    tracked, others = set[bytes](), set[bytes]()
    if not selected:
        return tracked, others
    literal = (":(literal)" + os.fsdecode(name) for name in selected)
    args = ("ls-files", "-z", "-t", "--cached", "--others", "--", *literal)
    _, raw = _git(repo.root, repo.env, repo.config, args)
    entries = raw.split(b"\0")
    if entries.pop() != b"":
        raise RuntimeError("unexpected git ls-files output")
    if len(entries) > MAX_PATHS:
        raise ValueError(f"deliverables cover more than {MAX_PATHS} files; narrow the selection")
    for entry in entries:
        tag, space, name = entry.partition(b" ")
        name = name.rstrip(b"/")
        if len(tag) != 1 or not space or not name:
            raise RuntimeError("unexpected git ls-files output")
        (others if tag == b"?" else tracked).add(name)
    return tracked, others - tracked


def _owner(name: bytes, selected: frozenset[bytes]) -> bytes:
    probe = name
    for _ in range(MAX_PATHS):
        if probe in selected:
            return probe
        probe, separator, _ = probe.rpartition(b"/")
        if not separator:
            break
    raise RuntimeError("git listed a path outside the selected deliverables")


def _source_kind(repo: _Repo, source: bytes) -> str:
    shown = os.fsdecode(source)
    resolved = (repo.root / shown).resolve()
    if resolved == repo.info_exclude:
        return "info_exclude"
    if repo.excludes_path is not None and resolved == repo.excludes_path:
        return "excludes_file"
    if not os.path.isabs(shown) and shown.rpartition("/")[2] == ".gitignore":
        return "gitignore"
    raise RuntimeError("unexpected ignore rule source")


def _match_rules(repo: _Repo, names: Sequence[bytes]) -> dict[bytes, dict[str, Any] | None]:
    assert len(names) <= MAX_PATHS + MAX_DELIVERABLES and len(set(names)) == len(names)
    rules: dict[bytes, dict[str, Any] | None] = {}
    if not names:
        return rules
    args = ("check-ignore", "-z", "-v", "-n", "--stdin")
    data = b"".join(name + b"\0" for name in names)
    _, raw = _git(repo.root, repo.env, repo.config, args, data=data, accept=(0, 1))
    fields = raw.split(b"\0")
    if fields.pop() != b"" or len(fields) != 4 * len(names):
        raise RuntimeError("unexpected git check-ignore output")
    kinds: dict[bytes, str] = {}
    for index, name in enumerate(names):
        source, line, pattern, path = fields[4 * index:4 * index + 4]
        if path != name:
            raise RuntimeError("unexpected git check-ignore output")
        if not source:
            rules[name] = None
            continue
        if not line.isdigit() or len(line) > 9 or int(line) < 1 or not pattern:
            raise RuntimeError("unexpected git check-ignore rule")
        if source not in kinds:
            kinds[source] = _source_kind(repo, source)
        rules[name] = {
            "source": _show(source), "kind": kinds[source], "line": int(line),
            "pattern": _show(pattern), "negated": pattern.startswith(b"!"),
        }
    return rules


def _rows(repo: _Repo, selected: Sequence[bytes]) -> list[dict[str, Any]]:
    blocked = {name for name in selected if _beyond_symlink(repo.root, name)}
    live = [name for name in selected if name not in blocked]
    tracked, others = _list_files(repo, live)
    owners = frozenset(live)
    owned = {name: _owner(name, owners) for name in sorted(tracked | others)}
    bare = sorted(owners - set(owned.values()))
    rules = _match_rules(repo, [*sorted(others), *bare])
    statuses = dict.fromkeys(blocked, "beyond_symlink")
    statuses.update(dict.fromkeys(tracked, "tracked"))
    for name in others:
        rule = rules[name]
        statuses[name] = "ignored" if rule is not None and not rule["negated"] else "addable"
    for name in bare:
        exists = os.path.lexists(repo.root / os.fsdecode(name))
        statuses[name] = "nothing_to_add" if exists else "missing"
    assert len(statuses) == len(blocked) + len(tracked) + len(others) + len(bare)
    return [
        {"path": _show(name), "deliverable": _show(owned.get(name, name)),
         "status": statuses[name], "rule": rules.get(name)}
        for name in sorted(statuses)
    ]


def build_report(
    repo: Path, deliverables: Sequence[str], excludes_file: Path | None = None
) -> dict[str, Any]:
    selected = _normalize(deliverables)
    context = _open_repo(repo, excludes_file)
    rows = _rows(context, selected)
    counts = {status: sum(row["status"] == status for row in rows) for status in STATUSES}
    assert sum(counts.values()) == len(rows) >= len({row["deliverable"] for row in rows})
    return {
        "repo": _show(os.fsencode(context.root)),
        "excludes_file": context.excludes_file,
        "deliverables": [_show(name) for name in selected],
        "ok": counts["ignored"] == 0,
        "counts": counts,
        "paths": rows,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.ignored_deliverables",
        description="Report which deliverables git add would skip and the ignore rule that decides it. "
                    "Reads the worktree and the index; never writes the index.",
        epilog="A rule is listed as SOURCE:LINE PATTERN. A negated rule (!pattern) keeps the path addable. "
               "A file below an ignored directory reports the rule of that directory.",
    )
    parser.add_argument(
        "--repo", type=Path, default=Path("."),
        help="seat worktree or a directory inside it (default: current directory)",
    )
    parser.add_argument(
        "--deliverable", "--path", metavar="PATH", action="append", required=True,
        help=f"literal file or directory from the worktree root; repeat for up to {MAX_DELIVERABLES}",
    )
    parser.add_argument(
        "--excludes-file", type=Path, metavar="FILE",
        help="apply this file as core.excludesFile (default: the repository-local setting, "
             "never the global one)",
    )
    parser.add_argument("--ignored-only", action="store_true", help="list only the ignored paths")
    parser.add_argument("--json", action="store_true", help="print canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 when git add would skip a path")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _text(value: str) -> str:
    return value if value.isprintable() else json.dumps(value)


def _text_report(report: Mapping[str, Any]) -> str:
    counts = " ".join(f"{status}={report['counts'][status]}" for status in STATUSES)
    lines = [f"repo {_text(report['repo'])}: {counts}"]
    for row in report["paths"]:
        rule = row["rule"]
        why = "-" if rule is None else f"{_text(rule['source'])}:{rule['line']}\t{_text(rule['pattern'])}"
        lines.append(f"{row['status']}\t{_text(row['path'])}\t{why}")
    return "\n".join(lines)


def _write_report(out: Path, report: Mapping[str, Any], payload: str) -> None:
    target = out.parent.resolve() / out.name
    if ".git" in target.parts or target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("--out must name a regular report file outside Git metadata")
    root = Path(report["repo"])
    for name in report["deliverables"]:
        selected = root / name
        if target.is_relative_to(selected) or selected.is_relative_to(target):
            raise ValueError("--out conflicts with a deliverable")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        staged = Path(temporary) / "report"
        staged.write_text(payload, encoding="utf-8", newline="\n")
        staged.replace(target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, args.deliverable, args.excludes_file)
        shown = report
        if args.ignored_only:
            shown = {**report, "paths": [row for row in report["paths"] if row["status"] == "ignored"]}
        payload = (canon(shown) if args.json else _text_report(shown)) + "\n"
        if args.out is not None:
            _write_report(args.out, report, payload)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(payload)
    return int(args.strict and not report["ok"])


_DST_SEED = 2517
_DST_TRACKED = {
    ".gitignore": "*.db\nbuild/\n!build/keep.txt\n*.log\n!keep.log\n\\!bang\n",
    "sub/.gitignore": "!keep.db\nlocal.txt\n",
    "README.md": "readme\n",
    "tracked.db": "tracked\n",
}
_DST_DELIVERABLES = (
    "a.db", "build/", "z.log", "keep.log", "!bang", "sub/keep.db", "sub/local.txt", "notes.txt",
    "old.bak", "plain.txt", "dir with space/glob[ab].txt", "weird/", "tracked.db", "README.md", "gone.txt",
    "gone.db", "empty/", "link/local.txt",
)
_DST_CASES = (
    ("a.db", "ignored", ".gitignore", 1),
    ("build/keep.txt", "ignored", ".gitignore", 2),
    ("build/out.bin", "ignored", ".gitignore", 2),
    ("z.log", "ignored", ".gitignore", 4),
    ("keep.log", "addable", ".gitignore", 5),
    ("!bang", "ignored", ".gitignore", 6),
    ("sub/keep.db", "addable", "sub/.gitignore", 1),
    ("sub/local.txt", "ignored", "sub/.gitignore", 2),
    ("notes.txt", "ignored", ".git/info/exclude", 1),
    ("old.bak", "addable", "", 0),
    ("plain.txt", "addable", "", 0),
    ("dir with space/glob[ab].txt", "addable", "", 0),
    ("weird/t\tb.db", "ignored", ".gitignore", 1),
    ("tracked.db", "tracked", "", 0),
    ("README.md", "tracked", "", 0),
    ("gone.txt", "missing", "", 0),
    ("gone.db", "missing", ".gitignore", 1),
    ("empty", "nothing_to_add", "", 0),
    ("link/local.txt", "beyond_symlink", "", 0),
)


def _dst_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _dst_fixture(root: Path) -> tuple[Path, Path]:
    repo, excludes = root / "repo", (root / "global-ignore").resolve()
    repo.mkdir()
    run_git(["init", "-q", "-b", "main"], cwd=repo)
    for name, text in _DST_TRACKED.items():
        _dst_write(repo / name, text)
    run_git(["add", "-f", "--", *_DST_TRACKED], cwd=repo)
    run_git(["commit", "-q", "-m", "dst"], cwd=repo)
    for name, status, _, _ in _DST_CASES:
        if status in ("ignored", "addable"):
            _dst_write(repo / name, "x\n")
    (repo / "empty").mkdir()
    (repo / "link").symlink_to("sub")
    _dst_write(repo / "dir with space" / "globa.txt", "x\n")
    _dst_write(repo / ".git" / "info" / "exclude", "notes.txt\n")
    _dst_write(excludes, "*.bak\n")
    run_git(["config", "core.untrackedCache", "true"], cwd=repo)
    run_git(["status", "--porcelain"], cwd=repo)
    _dst_write(root / "fsmonitor", "#!/bin/sh\ntouch fsmonitor-ran\n")
    (root / "fsmonitor").chmod(0o755)
    run_git(["config", "core.fsmonitor", str(root / "fsmonitor")], cwd=repo)
    return repo, excludes


def _dst_state(repo: Path) -> tuple[bytes, int, list[str]]:
    index = repo / ".git" / "index"
    names = sorted(str(path.relative_to(repo)) for path in repo.rglob("*"))
    assert 0 < len(names) <= MAX_PATHS and not (repo / ".git" / "index.lock").exists()
    return index.read_bytes(), index.stat().st_mtime_ns, names


def _dst_oracle(repo: Path, scratch: Path, excludes: Path | None) -> set[str]:
    shutil.copytree(repo, scratch, symlinks=True)
    config = [] if excludes is None else ["-c", f"core.excludesFile={excludes}"]
    run_git([*config, "add", "-A", "--", "."], cwd=scratch)
    raw = run_git(["ls-files", "-z", "--cached"], cwd=scratch).stdout
    return {_show(name) for name in raw.split(b"\0") if name}


def _dst_agrees(report: Mapping[str, Any], staged: set[str]) -> None:
    for row in report["paths"]:
        rule, status = row["rule"], row["status"]
        assert status in STATUSES and (rule is None or rule["kind"] in SOURCE_KINDS), row
        assert row["path"] == row["deliverable"] or row["path"].startswith(row["deliverable"] + "/"), row
        if status in ("addable", "tracked"):
            assert row["path"] in staged, row
        if status == "ignored":
            assert row["path"] not in staged and rule is not None and not rule["negated"], row
    assert report["ok"] is (report["counts"]["ignored"] == 0)
    assert sum(report["counts"].values()) == len(report["paths"])


def _dst_expected(report: Mapping[str, Any], excludes: Path | None) -> None:
    rows = {row["path"]: row for row in report["paths"]}
    assert list(rows) == sorted(name for name, _, _, _ in _DST_CASES)
    for name, status, source, line in _DST_CASES:
        if name == "old.bak" and excludes is not None:
            status, source, line = "ignored", str(excludes), 1
        row = rows[name]
        rule = row["rule"]
        assert row["status"] == status and (rule is None) is (source == ""), row
        if rule is not None:
            kind = "info_exclude" if source.startswith(".git/") else "gitignore"
            kind = "excludes_file" if name == "old.bak" else kind
            assert (rule["source"], rule["line"], rule["kind"]) == (source, line, kind), row
            assert rule["negated"] is (status == "addable"), row
    assert report["ok"] is False and report["counts"]["ignored"] == 8 + (excludes is not None)
    assert report["excludes_file"] == (None if excludes is None else str(excludes))


def _dst_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_cli_checks(root: Path, repo: Path, excludes: Path) -> None:
    base = ["--repo", str(repo)] + [item for name in _DST_DELIVERABLES for item in ("--deliverable", name)]
    want = build_report(repo, _DST_DELIVERABLES)
    code, out, err = _dst_cli(*base, "--json")
    assert (code, err) == (0, "") and out == canon(want) + "\n"
    assert _dst_cli(*base, "--json", "--strict") == (1, out, "")
    code, text, err = _dst_cli(*base)
    assert (code, err) == (0, "") and not text.startswith("{")
    assert "\nignored\ta.db\t.gitignore:1\t*.db\n" in text and '"weird/t\\tb.db"' in text
    assert "\naddable\tplain.txt\t-\n" in text and "\naddable\tkeep.log\t.gitignore:5\t!keep.log\n" in text
    for flag, sink in (("--json", root / "nested" / "out.json"), ("--strict", root / "out.txt")):
        code, shown, err = _dst_cli(*base, flag, "--out", str(sink))
        assert (code, err) == (int(flag == "--strict"), "")
        assert sink.read_bytes() == shown.encode("utf-8") and os.listdir(sink.parent).count(sink.name) == 1
    code, out, err = _dst_cli(*base, "--json", "--ignored-only")
    only = json.loads(out)
    assert (code, err) == (0, "") and only["counts"] == want["counts"]
    assert [row["path"] for row in only["paths"]] == sorted(
        name for name, status, _, _ in _DST_CASES if status == "ignored"
    )
    clean = ["--path", "keep.log", "--deliverable", "tracked.db", "--path", "old.bak", "--strict", "--json"]
    code, out, err = _dst_cli("--repo", str(repo / "sub"), *clean)
    assert (code, err) == (0, "") and json.loads(out)["ok"] is True
    code, out, err = _dst_cli("--repo", str(repo), *clean, "--excludes-file", str(excludes))
    rules = {row["path"]: row["rule"] for row in json.loads(out)["paths"]}
    assert (code, err) == (1, "") and rules["old.bak"]["kind"] == "excludes_file"
    with chdir(repo / "build"):
        code, out, err = _dst_cli("--deliverable", "notes.txt", "--json", "--strict")
    assert (code, err) == (1, "") and json.loads(out)["paths"][0]["rule"]["kind"] == "info_exclude"
    code, out, err = _dst_cli("--help")
    flags = ("--repo", "--deliverable", "--path", "--excludes-file", "--ignored-only", "--json", "--strict", "--out")
    assert (code, err) == (0, "") and all(flag in out for flag in flags)


def _dst_failures(root: Path, repo: Path) -> None:
    unsafe = ("../x", "/etc/passwd", ".git/config", "a\\b", "a//b", "./a.db", "c:x", "sub/.git/x", "")
    run_git(["init", "-q", "--bare", str(root / "bare.git")], cwd=root)
    here = ["--repo", str(repo)]
    runs = [[*here, "--deliverable", path] for path in unsafe]
    runs += [here, ["--bogus"], [*here, "--deliverable", "a.db", "--out"]]
    runs += [[*here, *(["--deliverable", "a.db"] * (MAX_DELIVERABLES + 1))]]
    runs += [["--repo", str(root / name), "--deliverable", "a.db"] for name in ("bare.git", "nope")]
    runs += [[*here, "--deliverable", "a.db", "--excludes-file", str(root / "nope")]]
    runs += [
        [*here, "--deliverable", name, "--out", str(repo / sink)]
        for name, sink in (("a.db", "a.db"), ("build/", "build/report"), ("a.db", ".git/report"), ("sub/x", "sub"))
    ]
    for argv in runs:
        code, out, err = _dst_cli(*argv)
        assert code == 2 and out == "" and "error" in err, argv
    assert (repo / "a.db").read_text(encoding="utf-8") == "x\n"
    assert not (repo / "build" / "report").exists() and not (repo / ".git" / "report").exists()


def _dst_reply(code: int, edit: Callable[[bytes], bytes]) -> Callable[[_Proc], _Proc]:
    return lambda proc: subprocess.CompletedProcess(proc.args, code, edit(proc.stdout), b"")


def _dst_fault(repo: Path, sink: Path, command: str, fault: BaseException | Callable[[_Proc], _Proc]) -> str:
    real = run_git
    calls: list[str] = []

    def faulty(args: Sequence[str], **options: Any) -> _Proc:
        if command not in args:
            return real(args, **options)
        calls.append(command)
        if isinstance(fault, BaseException):
            raise fault
        return fault(real(args, **options))

    argv = ("--repo", str(repo), "--deliverable", "build/", "--path", "a.db", "--json", "--out", str(sink))
    with patch.object(sys.modules[__name__], "run_git", faulty):
        code, out, err = _dst_cli(*argv)
    assert calls == [command], (command, calls)
    assert code == 2 and out == "" and "error:" in err and not sink.exists(), (command, err)
    return err


def _dst_faults(root: Path, repo: Path, rng: random.Random) -> None:
    sink = root / "fault.json"
    cuts = sorted(rng.sample(range(1, 60), 3))
    faults: list[tuple[str, BaseException | Callable[[_Proc], _Proc], str]] = [
        ("rev-parse", _dst_reply(128, bytes), "worktree"),
        ("rev-parse", _dst_reply(0, lambda raw: raw.replace(b"/", b"", 1)), "worktree"),
        ("config", _dst_reply(3, bytes), "git config failed (3)"),
        ("ls-files", subprocess.TimeoutExpired("git", GIT_TIMEOUT), "timed out"),
        ("ls-files", _dst_reply(0, lambda raw: raw[:-1]), "ls-files output"),
        ("ls-files", _dst_reply(0, lambda raw: b"?bad\0"), "ls-files output"),
        ("ls-files", _dst_reply(0, lambda raw: b"? a.db\0" * (MAX_PATHS + 1)), "narrow"),
        ("ls-files", _dst_reply(0, lambda raw: b"? stray.db\0"), "outside the selected"),
        ("check-ignore", OSError("injected"), "could not run git check-ignore"),
        ("check-ignore", _dst_reply(128, bytes), "git check-ignore failed (128)"),
        ("check-ignore", _dst_reply(0, lambda raw: raw.replace(b"\x002\x00", b"\0x\0")), "rule"),
        ("check-ignore", _dst_reply(0, lambda raw: raw.replace(b".gitignore\0", b"/else/rules\0")), "source"),
        ("check-ignore", _dst_reply(0, lambda raw: raw.replace(b"a.db\0", b"b.db\0")), "check-ignore output"),
    ]
    faults += [
        ("check-ignore", _dst_reply(0, lambda raw, cut=cut: raw[:-cut]), "check-ignore output") for cut in cuts
    ]
    for command, fault, expected in faults:
        assert expected in _dst_fault(repo, sink, command, fault), (command, expected)
    recovered = build_report(repo, ["build/", "a.db"])
    assert recovered["counts"]["ignored"] == 3 and not sink.exists()


def _dst_configured(root: Path, repo: Path, excludes: Path) -> None:
    copy, other = root / "configured", (root / "other-ignore").resolve()
    shutil.copytree(repo, copy, symlinks=True)
    run_git(["config", "core.excludesFile", str(excludes)], cwd=copy)
    _dst_write(other, "plain.txt\n")
    local = build_report(copy, ["old.bak", "plain.txt"])
    assert local["excludes_file"] == str(excludes) and local["counts"]["ignored"] == 1
    rule = local["paths"][0]["rule"]
    assert (rule["source"], rule["kind"], rule["line"], rule["pattern"]) == (str(excludes), "excludes_file", 1, "*.bak")
    _dst_agrees(local, _dst_oracle(copy, root / "configured-oracle", excludes))
    flagged = build_report(copy, ["old.bak", "plain.txt"], other)
    assert [row["status"] for row in flagged["paths"]] == ["addable", "ignored"]
    assert flagged["excludes_file"] == str(other)


def _dst_random(root: Path, rng: random.Random, rounds: int) -> None:
    names = ("a.txt", "b.log", "c.db", "d/a.txt", "d/b.log", "d/e/c.db", "f/keep.log", "f/g/a.txt")
    patterns = (
        "*.log", "!keep.log", "d/", "/a.txt", "*.db", "!d/e/c.db", "f/g", "**/a.txt", "!f/", "e/",
        "d/*", "!d/e", "!*.txt", "f/**", "!/f/g/", "[ab].*", ".gitignore",
    )
    assert 0 < rounds <= 16
    for index in range(rounds):
        repo = root / f"random-{index}"
        for name in names:
            _dst_write(repo / name, "x\n")
        run_git(["init", "-q", "-b", "main"], cwd=repo)
        _dst_write(repo / ".gitignore", "".join(line + "\n" for line in rng.sample(patterns, 6)))
        _dst_write(repo / "d" / ".gitignore", "".join(line + "\n" for line in rng.sample(patterns, 3)))
        report = build_report(repo, ["a.txt", "b.log", "c.db", "d/", "f"])
        assert not (repo / ".git" / "index").exists()
        assert {row["path"] for row in report["paths"]} == {*names, "d/.gitignore"}, index
        _dst_agrees(report, _dst_oracle(repo, root / f"random-oracle-{index}", None))


def _dst_run(root: Path) -> None:
    rng = random.Random(_DST_SEED)
    repo, excludes = _dst_fixture(root)
    before = _dst_state(repo)
    report = build_report(repo, _DST_DELIVERABLES)
    assert report == build_report(repo, [*reversed(_DST_DELIVERABLES), "a.db", "build", "weird"])
    _dst_expected(report, None)
    _dst_agrees(report, _dst_oracle(repo, root / "oracle", None))
    with_global = build_report(repo, _DST_DELIVERABLES, excludes)
    _dst_expected(with_global, excludes)
    _dst_agrees(with_global, _dst_oracle(repo, root / "oracle-global", excludes))
    _dst_cli_checks(root, repo, excludes)
    _dst_failures(root, repo)
    _dst_faults(root, repo, rng)
    assert _dst_state(repo) == before
    _dst_configured(root, repo, excludes)
    _dst_random(root, rng, 4)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        _dst_run(Path(temporary))


if __name__ == "__main__":
    raise SystemExit(main())
