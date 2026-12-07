from __future__ import annotations

import argparse
import io
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, TypedDict

from . import rt_common
from .submodule_checkout_check import GIT_TIMEOUT, _bounded_output, _git_environment

MAX_OBJECTS = 200_000
MAX_EXAMPLES = 16
MAX_ALTERNATES_BYTES = 64 << 10
OID = re.compile(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class Report(TypedDict):
    ok: bool
    status: str
    commit: str
    reachable_objects: int
    borrowed_objects: int
    borrowed_examples: list[str]


def _git(gitdir: Path, *args: str, primary: Path | None = None, stdin: BinaryIO | None = None) -> bytes:
    assert gitdir.is_absolute() and args
    env = _git_environment()
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_GRAFT_FILE=os.devnull)
    if primary is not None:
        assert primary.is_absolute()
        env["GIT_OBJECT_DIRECTORY"] = str(primary)
    argv = [*rt_common.GIT, "-c", "core.commitGraph=false", f"--git-dir={gitdir}", *args]
    with subprocess.Popen(
        argv, env=env, stdin=subprocess.DEVNULL if stdin is None else stdin,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    ) as process:
        code, stdout, stderr = _bounded_output(process, GIT_TIMEOUT)
    if code != 0:
        raise ValueError(f"git {args[0]} failed: {stderr[-400:].decode('utf-8', 'replace').strip()}")
    return stdout


def _configured(objects: Path) -> bool:
    assert objects.is_absolute()
    try:
        fd = os.open(objects / "info/alternates", os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("objects/info/alternates is not a regular file")
        data = handle.read(MAX_ALTERNATES_BYTES + 1)
    if len(data) > MAX_ALTERNATES_BYTES:
        raise ValueError("objects/info/alternates exceeds the size limit")
    return any(line and not line.startswith(b"#") for line in data.split(b"\n"))


def _reachable(gitdir: Path, pin: bytes) -> tuple[bytes, int]:
    assert OID.fullmatch(pin)
    graph = _git(gitdir, "rev-list", "--objects", "--no-object-names", "--missing=print",
                 pin.decode("ascii"), "--")
    count = graph.count(b"\n")
    if not 0 < count <= MAX_OBJECTS:
        raise ValueError(f"commit walk is empty or exceeds {MAX_OBJECTS} objects")
    for line in io.BytesIO(graph):
        if line.startswith(b"?"):
            raise ValueError(f"object unavailable even with alternates: {line[1:129].rstrip()!r}")
        if len(line) != len(pin) + 1 or not OID.fullmatch(line[:-1]) or not line.endswith(b"\n"):
            raise ValueError("invalid object ID in commit walk")
    if not graph.startswith(pin + b"\n"):
        raise ValueError("commit walk did not start at the requested commit")
    return graph, count


def _primary_view(view: Path, objects: Path) -> None:
    assert view.is_absolute() and objects.is_absolute() and view != objects
    for number in range(257):
        name = "pack" if number == 256 else f"{number:02x}"
        source = objects / name
        if source.is_dir():
            (view / name).symlink_to(source, target_is_directory=True)
    assert not (view / "info").exists()


def _missing(gitdir: Path, view: Path | None, queries: BinaryIO, count: int) -> list[bytes]:
    assert 0 < count <= MAX_OBJECTS
    queries.seek(0)
    result = _git(gitdir, "cat-file", "--batch-check=%(objecttype)", primary=view, stdin=queries)
    queries.seek(0)
    missing: list[bytes] = []
    rows = io.BytesIO(result)
    for _ in range(count):
        oid = queries.readline(66).removesuffix(b"\n")
        row = rows.readline(80)
        if row == oid + b" missing\n":
            missing.append(oid)
        elif row not in (b"commit\n", b"tree\n", b"blob\n"):
            raise ValueError("unexpected object lookup result")
    if queries.read(1) or rows.read(1):
        raise ValueError("object lookup count does not match the commit walk")
    return missing


def _borrowed(repo: Path, gitdir: Path, objects: Path, graph: bytes, count: int) -> list[bytes]:
    scratch = Path("/tmp").resolve(strict=True)
    if scratch.is_relative_to(repo) or scratch.is_relative_to(objects.parent):
        raise ValueError("no temporary object view outside the repository")
    with tempfile.TemporaryDirectory(prefix="rs-primary-", dir=scratch) as name:
        view = Path(name)
        _primary_view(view, objects)
        with tempfile.TemporaryFile(dir=view) as queries:
            queries.write(graph)
            missing = _missing(gitdir, view, queries, count)
            if missing:
                queries.seek(0)
                queries.truncate()
                for oid in missing:
                    queries.write(oid + b"\n")
                unavailable = _missing(gitdir, None, queries, len(missing))
                if unavailable:
                    raise ValueError(f"object unavailable even with alternates: {unavailable[0].decode('ascii')}")
    assert len(missing) <= count
    return missing


def build_report(repo: Path, commit: str = "HEAD") -> Report:
    assert isinstance(repo, Path) and isinstance(commit, str)
    if not commit or len(commit) > 4096:
        raise ValueError("expected a nonempty commit revision of at most 4096 characters")
    repo = repo.resolve(strict=True)
    gitdir = repo / ".git" if (repo / ".git").exists() else repo
    raw = _git(gitdir, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    objects = Path(os.fsdecode(raw.removesuffix(b"\n"))).resolve(strict=True)
    configured = _configured(objects)
    pin = _git(gitdir, "rev-parse", "--verify", "--end-of-options", commit + "^{commit}").rstrip(b"\n")
    if not OID.fullmatch(pin):
        raise ValueError("revision did not resolve to one commit")
    graph, count = _reachable(gitdir, pin)
    borrowed = _borrowed(repo, gitdir, objects, graph, count) if configured else []
    status = "borrowed" if borrowed else "redundant" if configured else "self_contained"
    return {
        "ok": not borrowed, "status": status, "commit": pin.decode("ascii"),
        "reachable_objects": count, "borrowed_objects": len(borrowed),
        "borrowed_examples": [oid.decode("ascii") for oid in borrowed[:MAX_EXAMPLES]],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.git_alternate_dependency",
        description="Check whether a commit needs objects from the repository's on-disk alternates, without fetching or changing the checkout.",
        epilog="Walks the pinned commit, trees, blobs, and parents to Git's shallow boundary. Ignores other refs, gitlinks, and caller Git environment overrides. Exit: 0 self-contained or redundant, 1 borrowed, 2 cannot inspect.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="worktree root or bare repository")
    parser.add_argument("--commit", default="HEAD", help="revision to inspect (default: HEAD)")
    parser.add_argument("--json", action="store_true", help="print a machine-readable report")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, args.commit)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    else:
        print(f"{report['commit']}: {report['status']}; {report['borrowed_objects']} of {report['reachable_objects']} reachable objects borrowed")
        if report["borrowed_examples"]:
            print("Borrowed object IDs:", *report["borrowed_examples"])
    return 0 if report["ok"] else 1


def _dst_snapshot(repo: Path) -> dict[str, tuple[bytes, int]]:
    paths = ("task", "untracked", ".git/index", ".git/HEAD", ".git/refs/heads/main", ".git/objects/info/alternates")
    return {p: ((repo / p).read_bytes(), (repo / p).stat().st_ctime_ns) for p in paths}


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    source = root / "source"
    pin = rt_common.seed_commit(source, {"task": "first\n"}, "first")
    assert build_report(source)["status"] == "self_contained"
    task = root / "task"
    rt_common.run_git(["clone", "--shared", "--", str(source), str(task)])
    first = build_report(task)
    assert first["commit"] == pin and first["status"] == "borrowed"
    assert first["borrowed_objects"] == first["reachable_objects"] == 3
    (task / "task").write_text("second\n")
    rt_common.run_git(["commit", "-qam", "second"], cwd=task)
    (task / "task").write_text("dirty\n")
    (task / "untracked").write_text("untouched\n")
    before = _dst_snapshot(task)
    second = build_report(task)
    assert not second["ok"] and second["reachable_objects"] == 6
    assert set(second["borrowed_examples"]) == set(first["borrowed_examples"])
    assert build_report(task, "HEAD^") == first and _dst_snapshot(task) == before
    rt_common.run_git(["repack", "-a", "-d"], cwd=task)
    before = _dst_snapshot(task)
    packed = build_report(task)
    assert packed["ok"] and packed["status"] == "redundant" and packed["borrowed_objects"] == 0
    assert packed["commit"] == second["commit"] and packed["reachable_objects"] == 6
    assert _dst_snapshot(task) == before


if __name__ == "__main__":
    raise SystemExit(main())
