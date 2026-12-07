from __future__ import annotations

import argparse
import hashlib
import io
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, run_git, seed_commit

SCHEMA = 1
MAX_ENTRIES = 200_000
MAX_DEPTH = 64
MAX_PEELS = 8
MAX_REV_CHARS = 1024
MAX_GIT_OUTPUT = 64 << 20
DEFAULT_LIMIT = 256
GIT_TIMEOUT = 30.0
DST_SEED = 2542
_OID_RE = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_TREE_MODE = b"40000"
_GITLINK_MODE = b"160000"
_BLOB_MODES = frozenset((b"100644", b"100664", b"100755", b"120000"))
_PEEL_HEADERS = {b"commit": b"tree ", b"tag": b"object "}

type _Proc = subprocess.CompletedProcess[bytes]
type _Entry = tuple[bytes, str]


@dataclass
class _Scan:
    files: list[_Entry] = field(default_factory=list)
    lost_trees: list[_Entry] = field(default_factory=list)
    trees: int = 0
    gitlinks: int = 0


def _environment() -> dict[str, str]:
    env = git_env(SEED_NAME, SEED_EMAIL)
    env.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    return env


def _git(repo: Path, env: Mapping[str, str], *args: str, data: bytes) -> bytes:
    assert args and env["GIT_NO_LAZY_FETCH"] == "1"
    try:
        proc = run_git(
            ("--no-lazy-fetch", *args), cwd=repo, env=env, data=data, timeout=GIT_TIMEOUT, check=False
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out") from None
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise RuntimeError(f"could not run git {args[0]}") from None
    if proc.returncode == 129:
        raise RuntimeError(f"git {args[0]} failed (129): Git 2.44 or newer is required for --no-lazy-fetch")
    if proc.returncode:
        tail = proc.stderr[-200:].decode("utf-8", "replace").strip().rpartition("\n")[2]
        raise RuntimeError(f"git {args[0]} failed ({proc.returncode}): {tail or 'no error output'}")
    if len(proc.stdout) > MAX_GIT_OUTPUT:
        raise RuntimeError(f"git {args[0]} output exceeds {MAX_GIT_OUTPUT} bytes")
    return proc.stdout


def _read_objects(
    repo: Path, env: Mapping[str, str], names: Sequence[str]
) -> list[tuple[str, bytes, bytes] | None]:
    assert 0 < len(names) <= MAX_ENTRIES
    raw = _git(repo, env, "cat-file", "--batch", data="".join(f"{name}\n" for name in names).encode("utf-8"))
    found: list[tuple[str, bytes, bytes] | None] = []
    pos = 0
    for name in names:
        end = raw.find(b"\n", pos)
        line = raw[pos:end] if end >= 0 else b""
        pos = end + 1
        if line == name.encode("utf-8") + b" missing":
            found.append(None)
            continue
        fields = line.split(b" ")
        if len(fields) != 3 or not _OID_RE.fullmatch(fields[0]) or not fields[2].isdigit() or len(fields[2]) > 12:
            raise RuntimeError("unexpected git cat-file output")
        size = int(fields[2])
        if raw[pos + size:pos + size + 1] != b"\n":
            raise RuntimeError("truncated git cat-file output")
        found.append((fields[0].decode("ascii"), fields[1], raw[pos:pos + size]))
        pos += size + 1
    if pos != len(raw):
        raise RuntimeError("git cat-file answered a different number of objects")
    return found


def _root_tree(repo: Path, env: Mapping[str, str], rev: str) -> tuple[str | None, str]:
    name = rev
    for _ in range(MAX_PEELS):
        found = _read_objects(repo, env, [name])[0]
        if found is None:
            raise ValueError(f"--rev: {name} is not an object in the local object store")
        oid, kind, body = found
        if kind == b"tree":
            return None, oid
        header = _PEEL_HEADERS.get(kind)
        target = body[len(header):body.find(b"\n")] if header and body.startswith(header) else b""
        if not _OID_RE.fullmatch(target):
            raise ValueError("--rev does not name a commit, tag or tree")
        if kind == b"commit":
            return oid, target.decode("ascii")
        name = target.decode("ascii")
    raise ValueError(f"--rev is nested in more than {MAX_PEELS} tags")


def _tree_entries(body: bytes, raw_len: int) -> list[tuple[bytes, bytes, str]]:
    assert raw_len in (20, 32)
    entries: list[tuple[bytes, bytes, str]] = []
    pos = 0
    for _ in range(MAX_ENTRIES + 1):
        if pos == len(body):
            return entries
        space = body.find(b" ", pos, pos + 8)
        nul = body.find(b"\0", space + 1) if space > pos else -1
        end = nul + 1 + raw_len
        if nul <= space + 1 or end > len(body) or b"/" in body[space + 1:nul]:
            raise RuntimeError("malformed tree object")
        entries.append((body[pos:space], body[space + 1:nul], body[nul + 1:end].hex()))
        pos = end
    raise ValueError(f"tree object exceeds {MAX_ENTRIES} entries")


def _expand(scan: _Scan, prefix: bytes, body: bytes, raw_len: int) -> list[_Entry]:
    children: list[_Entry] = []
    for mode, name, oid in _tree_entries(body, raw_len):
        if mode == _TREE_MODE:
            children.append((prefix + name + b"/", oid))
        elif mode == _GITLINK_MODE:
            scan.gitlinks += 1
        elif mode in _BLOB_MODES:
            scan.files.append((prefix + name, oid))
        else:
            raise RuntimeError("unexpected tree entry mode")
    return children


def _walk(repo: Path, env: Mapping[str, str], root: str) -> _Scan:
    scan = _Scan()
    level: list[_Entry] = [(b"", root)]
    for _ in range(MAX_DEPTH):
        if not level:
            return scan
        wanted = sorted({oid for _, oid in level})
        bodies = dict(zip(wanted, _read_objects(repo, env, wanted), strict=True))
        pending: list[_Entry] = []
        for prefix, oid in level:
            found = bodies[oid]
            if found is None:
                scan.lost_trees.append((prefix or b".", oid))
                continue
            if found[:2] != (oid, b"tree"):
                raise RuntimeError("tree entry does not name a tree")
            scan.trees += 1
            pending.extend(_expand(scan, prefix, found[2], len(root) // 2))
            if scan.trees + scan.gitlinks + len(scan.files) + len(pending) > MAX_ENTRIES:
                raise ValueError(f"tree exceeds {MAX_ENTRIES} entries")
        level = pending
    if level:
        raise ValueError(f"tree is nested deeper than {MAX_DEPTH} directories")
    return scan


def _absent_blobs(repo: Path, env: Mapping[str, str], oids: Sequence[str]) -> set[str]:
    assert len(oids) <= MAX_ENTRIES
    if not oids:
        return set()
    payload = "".join(f"{oid}\n" for oid in oids).encode("ascii")
    rows = _git(repo, env, "cat-file", "--batch-check=%(objecttype)", data=payload).split(b"\n")
    if len(rows) != len(oids) + 1 or rows[-1]:
        raise RuntimeError("git cat-file answered a different number of objects")
    absent: set[str] = set()
    for oid, row in zip(oids, rows[:-1], strict=True):
        if row == oid.encode("ascii") + b" missing":
            absent.add(oid)
        elif row != b"blob":
            raise RuntimeError("tracked file entry does not name a blob")
    return absent


def _shown(path: bytes) -> str:
    return path.decode("utf-8", "backslashreplace")


def build_report(repo: Path, rev: str = "HEAD", limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    if not isinstance(repo, Path) or not repo.is_dir():
        raise ValueError("--repo must be an existing directory")
    if not isinstance(rev, str) or not 0 < len(rev) <= MAX_REV_CHARS or "\n" in rev or "\0" in rev:
        raise ValueError(f"--rev must be one line of 1 to {MAX_REV_CHARS} characters")
    if type(limit) is not int or not 0 < limit <= MAX_ENTRIES:
        raise ValueError(f"--limit must be an integer from 1 to {MAX_ENTRIES}")
    env = _environment()
    commit, tree = _root_tree(repo, env, rev)
    scan = _walk(repo, env, tree)
    absent = _absent_blobs(repo, env, sorted({oid for _, oid in scan.files}))
    missing = [(path, "tree", oid) for path, oid in scan.lost_trees]
    missing.extend((path, "blob", oid) for path, oid in scan.files if oid in absent)
    missing.sort()
    blobs = len(missing) - len(scan.lost_trees)
    return {
        "schema": SCHEMA,
        "rev": rev,
        "commit": commit,
        "tree": tree,
        "ok": not missing,
        "status": "missing_trees" if scan.lost_trees else "missing_blobs" if blobs else "complete",
        "files": len(scan.files),
        "trees": scan.trees,
        "gitlinks": scan.gitlinks,
        "missing_blobs": blobs,
        "missing_trees": len(scan.lost_trees),
        "missing": [{"kind": kind, "oid": oid, "path": _shown(path)} for path, kind, oid in missing[:limit]],
        "truncated": len(missing) > limit,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"tree {report['tree']} rev={report['rev']} files={report['files']} "
        f"trees={report['trees']} gitlinks={report['gitlinks']}"
    ]
    for row in report["missing"]:
        path = row["path"] if row["path"].isprintable() else json.dumps(row["path"])
        lines.append(f"missing {row['kind']} {row['oid']}\t{path}")
    hidden = report["missing_blobs"] + report["missing_trees"] - len(report["missing"])
    if hidden:
        lines.append(f"... {hidden} more missing entries not shown; raise --limit")
    lines.append(
        f"status={report['status']} missing_blobs={report['missing_blobs']} "
        f"missing_trees={report['missing_trees']}"
    )
    return "\n".join(lines)


def _limit(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_ENTRIES}") from exc
    if not 0 < value <= MAX_ENTRIES:
        raise argparse.ArgumentTypeError(f"must be an integer from 1 to {MAX_ENTRIES}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.offline_seed_blobs",
        description="Name the tracked files of a seed revision whose Git blobs are absent from the local "
                    "object store, with lazy fetching disabled and without changing the repository.",
        epilog="A missing tree is named as a directory because the files below it cannot be listed. "
               "Gitlinks are counted, not checked. Exit codes: 0 report produced, "
               "1 --strict and an object is missing, 2 cannot inspect.",
    )
    parser.add_argument(
        "--repo", type=Path, default=Path("."),
        help="seed worktree, a directory inside it, or a bare repository (default: current directory)",
    )
    parser.add_argument("--rev", default="HEAD", help="commit, tag or tree that the offline checkout needs (default: HEAD)")
    parser.add_argument(
        "--limit", type=_limit, default=DEFAULT_LIMIT,
        help=f"largest number of missing entries to name; counts stay complete (default: {DEFAULT_LIMIT})",
    )
    parser.add_argument("--json", action="store_true", help="print canonical JSON instead of text")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a blob or tree is missing")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _write_out(out: Path, payload: str) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".offline-seed-blobs-") as temporary:
        staged = Path(temporary) / "report"
        staged.write_text(payload, encoding="utf-8", newline="\n")
        staged.replace(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, args.rev, args.limit)
        payload = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            _write_out(args.out, payload)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    sys.stdout.write(payload)
    return int(args.strict and not report["ok"])


_DST_FILES = {
    "README.md": "seed\n",
    "run.sh": "exit 0\n",
    "docs/guide.md": "guide\n",
    "src/app.py": "print('app')\n",
    "src/copy.py": "print('app')\n",
    "src/pkg/mod.py": "VALUE = 1\n",
    "src/pkg/data.txt": "payload\n",
}


def _dst_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(list(argv))
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_state(repo: Path) -> list[tuple[str, int, int]]:
    rows = []
    for path in sorted(repo.rglob("*")):
        if path.is_file():
            info = path.stat()
            rows.append((path.relative_to(repo).as_posix(), info.st_size, info.st_mtime_ns))
    assert 0 < len(rows) < 1_000
    return rows


def _dst_drop(git_dir: Path, oid: str) -> None:
    (git_dir / "objects" / oid[:2] / oid[2:]).unlink()


def _dst_complete(root: Path) -> tuple[Path, dict[str, tuple[str, str]], dict[str, Any]]:
    source = root / "source"
    head = seed_commit(source, _DST_FILES, "seed")
    listing = run_git(["ls-tree", "-r", "-t", "--full-tree", "HEAD"], cwd=source).stdout.decode("ascii")
    table: dict[str, tuple[str, str]] = {}
    for line in listing.splitlines():
        meta, path = line.split("\t")
        table[path] = (meta.split(" ")[1], meta.split(" ")[2])
    before = _dst_state(source)
    report = build_report(source)
    assert _dst_state(source) == before
    assert report["ok"] and report["status"] == "complete" and report["commit"] == head
    assert report["files"] == len(_DST_FILES) and report["gitlinks"] == 0
    assert report["trees"] == 1 + sum(kind == "tree" for kind, _ in table.values()) == 4
    assert report["missing"] == [] and not report["truncated"]
    assert report["missing_blobs"] == report["missing_trees"] == 0
    return source, table, report


def _dst_record(repo: Path) -> tuple[dict[str, Any], list[_Proc]]:
    real = run_git
    calls: list[_Proc] = []

    def recording(args: Sequence[str], **options: Any) -> _Proc:
        env = options["env"]
        assert args[0] == "--no-lazy-fetch" and env["GIT_NO_LAZY_FETCH"] == "1"
        assert env["GIT_ALLOW_PROTOCOL"] == "" and options["check"] is False
        calls.append(real(args, **options))
        return calls[-1]

    with patch.object(sys.modules[__name__], "run_git", recording):
        report = build_report(repo)
    return report, calls


def _dst_replay(calls: Sequence[_Proc], index: int, fault: Callable[[_Proc], _Proc]) -> Callable[..., _Proc]:
    steps = iter(range(len(calls)))

    def replay(args: Sequence[str], **options: Any) -> _Proc:
        step = next(steps)
        assert list(calls[step].args[-len(args):]) == list(args) and options["data"] is not None
        return fault(calls[step]) if step == index else calls[step]

    return replay


def _dst_holes(
    root: Path, source: Path, table: Mapping[str, tuple[str, str]], rng: random.Random
) -> tuple[Path, dict[str, Any], list[_Proc]]:
    holes = root / "holes"
    shutil.copytree(source, holes)
    blobs = {path: oid for path, (kind, oid) in table.items() if kind == "blob"}
    shared = blobs["src/app.py"]
    assert shared == blobs["src/copy.py"] and set(blobs) == set(_DST_FILES)
    victims = {shared, rng.choice(sorted(set(blobs.values()) - {shared}))}
    for oid in sorted(victims):
        _dst_drop(holes / ".git", oid)
    before = _dst_state(holes)
    want, calls = _dst_record(holes)
    assert _dst_state(holes) == before and len(calls) == 5
    rows = [{"kind": "blob", "oid": oid, "path": path} for path, oid in sorted(blobs.items()) if oid in victims]
    assert len(rows) == 3 and want["missing"] == rows and want["missing_blobs"] == 3
    assert not want["ok"] and want["status"] == "missing_blobs" and want["missing_trees"] == 0
    assert want["files"] == len(blobs) and want["trees"] == 4 and not want["truncated"]
    assert all((holes / row["path"]).is_file() for row in rows)
    return holes, want, calls


def _dst_cli_flags(root: Path, repo: Path, want: Mapping[str, Any], calls: Sequence[_Proc]) -> None:
    def run(*argv: str) -> tuple[int, str, str]:
        with patch.object(sys.modules[__name__], "run_git", _dst_replay(calls, -1, lambda proc: proc)):
            return _dst_cli("--repo", str(repo), *argv)

    code, out, err = run("--json")
    assert (code, err) == (0, "") and out == canon(want) + "\n"
    assert run("--json", "--strict") == (1, out, "")
    code, text, err = run("--strict")
    assert (code, err) == (1, "") and not text.startswith("{") and "status=missing_blobs" in text
    assert all(f"missing blob {row['oid']}\t{row['path']}\n" in text for row in want["missing"])
    assert run() == (0, text, "")
    for flags, sink in ((("--json",), root / "nested" / "out.json"), ((), root / "out.txt")):
        shown = run(*flags, "--out", str(sink))
        assert shown[0] == 0 and shown[1] and sink.read_text(encoding="utf-8") == shown[1]
    code, out, err = run("--json", "--limit", "1")
    limited = json.loads(out)
    assert (code, err) == (0, "") and limited["truncated"] and limited["missing"] == want["missing"][:1]
    assert {**limited, "missing": want["missing"], "truncated": False} == want
    assert "... 2 more missing entries not shown" in run("--limit", "1")[1]
    code, out, err = run("--out", str(root))
    assert code == 2 and out == "" and "error:" in err
    for name, value, needle in (("MAX_DEPTH", 2, "nested deeper"), ("MAX_ENTRIES", 3, "exceeds 3 entries")):
        with patch.object(sys.modules[__name__], name, value):
            code, out, err = run("--limit", "1")
        assert code == 2 and out == "" and needle in err, err


def _dst_raise(exc: Exception) -> Callable[[_Proc], _Proc]:
    def fault(proc: _Proc) -> _Proc:
        raise exc

    return fault


def _dst_reply(code: int, edit: Callable[[bytes], bytes]) -> Callable[[_Proc], _Proc]:
    return lambda proc: subprocess.CompletedProcess(proc.args, code, edit(proc.stdout), b"fatal: injected\n")


def _dst_fault_matrix(repo: Path, calls: Sequence[_Proc]) -> None:
    last = len(calls) - 1
    cases = [
        (index, needle, fault)
        for index in range(len(calls))
        for needle, fault in (
            ("timed out", _dst_raise(subprocess.TimeoutExpired("git", GIT_TIMEOUT))),
            ("could not run git", _dst_raise(FileNotFoundError("git"))),
            ("Git 2.44 or newer", _dst_reply(129, lambda out: b"")),
            ("failed (128): fatal: injected", _dst_reply(128, lambda out: out)),
            ("error:", _dst_reply(0, lambda out: out + b"x")),
            ("error:", _dst_reply(0, lambda out: b"")),
            ("error:", _dst_reply(0, lambda out: out[: len(out) // 2])),
        )
    ]
    cases.append((1, "does not name a tree", _dst_reply(0, lambda out: out.replace(b" tree ", b" blob ", 1))))
    cases.append((last, "does not name a blob", _dst_reply(0, lambda out: out.replace(b"blob\n", b"tree\n", 1))))
    cases.append((0, "commit, tag or tree", _dst_reply(0, lambda out: out.replace(b"\ntree ", b"\ntrie ", 1))))
    assert len(cases) == 7 * len(calls) + 3
    for index, needle, fault in cases:
        with patch.object(sys.modules[__name__], "run_git", _dst_replay(calls, index, fault)):
            code, out, err = _dst_cli("--repo", str(repo), "--json", "--strict")
        assert code == 2 and out == "" and "error:" in err and needle in err, (index, needle, err)


def _dst_lost_trees(holes: Path, table: Mapping[str, tuple[str, str]]) -> None:
    below = [path for path, (kind, _) in table.items() if kind == "blob" and path.startswith("src/pkg/")]
    lost_oid = table["src/pkg"][1]
    _dst_drop(holes / ".git", lost_oid)
    report = build_report(holes)
    assert not report["ok"] and report["status"] == "missing_trees" and report["missing_trees"] == 1
    assert {"kind": "tree", "oid": lost_oid, "path": "src/pkg/"} in report["missing"]
    assert report["files"] == len(_DST_FILES) - len(below) and report["trees"] == 3
    assert all(row["path"] not in below for row in report["missing"])
    _dst_drop(holes / ".git", report["tree"])
    rootless = build_report(holes)
    assert rootless["missing"] == [{"kind": "tree", "oid": report["tree"], "path": "."}]
    assert rootless["files"] == rootless["trees"] == rootless["missing_blobs"] == 0
    assert rootless["commit"] == report["commit"] and rootless["status"] == "missing_trees"


def _dst_partial(root: Path, source: Path, table: Mapping[str, tuple[str, str]]) -> None:
    run_git(["config", "uploadpack.allowFilter", "true"], cwd=source)
    partial = root / "partial.git"
    run_git(["clone", "-q", "--bare", "--filter=blob:none", source.as_uri(), str(partial)])
    blobs = sorted(path for path, (kind, _) in table.items() if kind == "blob")
    before = _dst_state(partial)
    report = build_report(partial)
    assert _dst_state(partial) == before
    assert report["status"] == "missing_blobs" and report["trees"] == 4
    assert [row["path"] for row in report["missing"]] == blobs
    assert report["files"] == report["missing_blobs"] == len(blobs)
    oid = table[blobs[0]][1]
    run_git(["cat-file", "-e", oid], cwd=partial)
    assert _absent_blobs(partial, _environment(), [oid]) == set() and _dst_state(partial) != before


def _dst_sha256(root: Path) -> None:
    repo = root / "sha256"
    run_git(["init", "-q", "--object-format=sha256", "-b", "main", str(repo)])
    (repo / "kept.txt").write_bytes(b"kept\n")
    (repo / "lost.txt").write_bytes(b"lost\n")
    (repo / "link").symlink_to("kept.txt")
    run_git(["add", "-A"], cwd=repo)
    run_git(["update-index", "--add", "--cacheinfo", f"160000,{'1' * 64},vendor"], cwd=repo)
    run_git(["commit", "-q", "-m", "sha256"], cwd=repo)
    oid = hashlib.sha256(b"blob 5\0lost\n").hexdigest()
    _dst_drop(repo / ".git", oid)
    report = build_report(repo)
    assert len(report["tree"]) == len(report["commit"]) == 64
    assert report["files"] == 3 and report["gitlinks"] == 1 and report["trees"] == 1
    assert report["missing"] == [{"kind": "blob", "oid": oid, "path": "lost.txt"}]


def _dst_cli_real(root: Path, source: Path, complete: Mapping[str, Any]) -> None:
    flags = ("--repo", "--rev", "--limit", "--json", "--strict", "--out")
    code, out, err = _dst_cli("--help")
    assert (code, err) == (0, "") and all(flag in out for flag in flags)
    args = build_parser().parse_args([])
    assert (args.repo, args.rev, args.limit, args.out) == (Path("."), "HEAD", DEFAULT_LIMIT, None)
    assert not args.json and not args.strict
    code, out, err = _dst_cli("--repo", str(source / "src"), "--rev", "main", "--json", "--strict")
    assert (code, err) == (0, "") and json.loads(out) == {**complete, "rev": "main"}
    run_git(["init", "-q", str(root / "unborn")])
    here = ["--repo", str(source)]
    runs = [[*here, "--rev", "absent"], ["--repo", str(root / "unborn")], ["--repo", str(root / "nowhere")]]
    runs += [[*here, "--limit", value] for value in ("0", "x", str(MAX_ENTRIES + 1))]
    runs += [[*here, "--rev", ""], [*here, "--rev", "a\nb"], [*here, "--bogus"], [*here, "--out"]]
    for argv in runs:
        code, out, err = _dst_cli(*argv)
        assert code == 2 and out == "" and "error:" in err, argv


def _dst_run(root: Path) -> None:
    rng = random.Random(DST_SEED)
    assert _shown(b"d/\xff") == "d/\\xff"
    source, table, complete = _dst_complete(root)
    holes, want, calls = _dst_holes(root, source, table, rng)
    _dst_cli_flags(root, holes, want, calls)
    _dst_fault_matrix(holes, calls)
    _dst_lost_trees(holes, table)
    _dst_partial(root, source, table)
    _dst_sha256(root)
    _dst_cli_real(root, source, complete)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="offline-seed-blobs-") as temporary:
        _dst_run(Path(temporary))


if __name__ == "__main__":
    raise SystemExit(main())
