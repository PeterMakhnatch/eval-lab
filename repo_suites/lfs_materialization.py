from __future__ import annotations

import argparse
import errno
import hashlib
import io
import json
import os
import random
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, BinaryIO

from .rt_common import SEED_EMAIL, SEED_NAME, canon, git_env, normalize_claim, run_git, seed_commit

SCHEMA = 1
MAX_FIXTURES = 256
MAX_POINTER_BYTES = 1024
MAX_LFS_SIZE = (1 << 63) - 1
HASH_CHUNK_BYTES = 1 << 20
GIT_TIMEOUT = 30.0
_OID_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_REGULAR_MODES = (b"100644", b"100755")
_POINTER_RE = re.compile(
    rb"version https://git-lfs\.github\.com/spec/v1\n"
    rb"oid sha256:([0-9a-f]{64})\n"
    rb"size ([0-9]{1,20})\n"
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.lfs_materialization",
        description="Check local fixtures against their committed Git LFS SHA-256 pointers without fetching.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="repository or a directory inside it")
    parser.add_argument(
        "--fixture",
        action="append",
        required=True,
        help="repo-relative fixture path; repeat for each fixture",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 when any fixture is not materialized")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _environment() -> dict[str, str]:
    env = git_env(SEED_NAME, SEED_EMAIL)
    env.update(
        GIT_ALLOW_PROTOCOL="",
        GIT_LITERAL_PATHSPECS="1",
        GIT_NO_LAZY_FETCH="1",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    return env


def _snapshot(repo: Path, env: Mapping[str, str]) -> tuple[Path, str]:
    top = run_git(["rev-parse", "--show-toplevel"], cwd=repo, env=env, timeout=GIT_TIMEOUT)
    root = Path(os.fsdecode(top.stdout.removesuffix(b"\n")))
    proc = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=root, env=env, timeout=GIT_TIMEOUT)
    head = proc.stdout.decode("ascii").strip()
    if not _OID_RE.fullmatch(head):
        raise ValueError("could not resolve an immutable HEAD commit")
    return root, head


def _normalize_fixtures(fixtures: Sequence[str]) -> list[str]:
    if isinstance(fixtures, (str, bytes)) or not 0 < len(fixtures) <= MAX_FIXTURES:
        raise ValueError(f"expected 1 to {MAX_FIXTURES} fixtures")
    paths: set[str] = set()
    for raw in fixtures:
        path = normalize_claim(raw)
        if path is None or path.endswith("/") or any(
            part.casefold() == ".git" for part in path.split("/")
        ):
            raise ValueError(f"unsafe fixture path: {raw!r}")
        paths.add(path)
    return sorted(paths)


def _tree_entries(
    root: Path, env: Mapping[str, str], head: str, paths: Sequence[str]
) -> tuple[dict[str, str], dict[str, int]]:
    assert 0 < len(paths) <= MAX_FIXTURES
    args = ["ls-tree", "-zl", "--full-tree", head, "--", *paths]
    raw = run_git(args, cwd=root, env=env, timeout=GIT_TIMEOUT).stdout
    sizes: dict[str, int] = {}
    entries: dict[str, str] = {}
    records = raw.split(b"\0")
    if records.pop() or len(records) > len(paths):
        raise ValueError("unexpected git ls-tree output")
    for record in records:
        metadata, separator, name = record.partition(b"\t")
        fields = metadata.split()
        path = os.fsdecode(name)
        if not separator or len(fields) != 4 or path not in paths:
            raise ValueError("unexpected git ls-tree entry")
        mode, kind, raw_oid, raw_size = fields
        oid = raw_oid.decode("ascii")
        if not _OID_RE.fullmatch(oid):
            raise ValueError("unexpected git object id")
        if mode not in _REGULAR_MODES or kind != b"blob":
            raise ValueError(f"fixture is not a regular file in HEAD: {path}")
        if not raw_size.isdigit():
            raise ValueError(f"committed fixture object is unavailable: {path}")
        entries[path] = oid
        sizes[oid] = int(raw_size)
    return entries, sizes


def _small_blobs(
    root: Path, env: Mapping[str, str], sizes: Mapping[str, int]
) -> dict[str, bytes]:
    assert len(sizes) <= MAX_FIXTURES
    selected = [oid for oid, size in sizes.items() if size <= MAX_POINTER_BYTES]
    if not selected:
        return {}
    requests = ("\n".join(selected) + "\n").encode("ascii")
    raw = run_git(["cat-file", "--batch"], cwd=root, env=env, data=requests, timeout=GIT_TIMEOUT).stdout
    blobs: dict[str, bytes] = {}
    stream = io.BytesIO(raw)
    for oid in selected:
        size = sizes[oid]
        if stream.readline() != f"{oid} blob {size}\n".encode("ascii"):
            raise ValueError(f"unexpected git cat-file header for {oid}")
        blobs[oid] = stream.read(size)
        if len(blobs[oid]) != size or stream.read(1) != b"\n":
            raise ValueError("truncated git cat-file response")
    if stream.read(1):
        raise ValueError("unexpected trailing git cat-file data")
    return blobs


def _parse_pointer(data: bytes) -> tuple[str, int] | None:
    assert len(data) <= MAX_POINTER_BYTES
    match = _POINTER_RE.fullmatch(data)
    if match is None:
        return None
    size = int(match.group(2))
    if size > MAX_LFS_SIZE:
        return None
    return match.group(1).decode("ascii"), size


def _open_checkout(root: Path, path: str) -> int | None:
    parts = path.split("/")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        with ExitStack() as directories:
            parent = os.open(root, flags | os.O_DIRECTORY)
            directories.callback(os.close, parent)
            for part in parts[:-1]:
                parent = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
                directories.callback(os.close, parent)
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"checkout fixture is not a regular file: {path}")
            fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent)
            if os.path.samestat(info, os.fstat(fd)):
                return fd
            os.close(fd)
            raise ValueError(f"checkout fixture changed while opening: {path}")
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"unsafe checkout fixture path: {path}") from exc
        raise


def _hash_file(handle: BinaryIO, size: int) -> str:
    assert 0 <= size <= MAX_LFS_SIZE
    digest = hashlib.sha256()
    remaining = size
    chunks = (size + HASH_CHUNK_BYTES - 1) // HASH_CHUNK_BYTES
    for _ in range(chunks):
        wanted = min(HASH_CHUNK_BYTES, remaining)
        data = handle.read(wanted)
        if len(data) != wanted:
            raise ValueError("checkout fixture changed while hashing")
        digest.update(data)
        remaining -= wanted
    assert remaining == 0
    if handle.read(1):
        raise ValueError("checkout fixture changed while hashing")
    return digest.hexdigest()


def _inspect_checkout(
    root: Path, path: str, pointer: bytes, expected_sha: str, expected_size: int
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "path": path,
        "expected_sha256": expected_sha,
        "expected_size": expected_size,
    }
    fd = _open_checkout(root, path)
    if fd is None:
        row["status"] = "missing"
        return row
    with os.fdopen(fd, "rb") as handle:
        actual_size = os.fstat(handle.fileno()).st_size
        row["actual_size"] = actual_size
        if actual_size == len(pointer):
            if handle.read(len(pointer) + 1) == pointer:
                row["status"] = "unfetched_pointer"
                return row
            handle.seek(0)
        if actual_size != expected_size:
            row["status"] = "size_mismatch"
            return row
        actual_sha = _hash_file(handle, actual_size)
        row["actual_sha256"] = actual_sha
        row["status"] = "materialized" if actual_sha == expected_sha else "sha256_mismatch"
    return row


def _audit_fixture(
    root: Path,
    path: str,
    oid: str | None,
    sizes: Mapping[str, int],
    blobs: Mapping[str, bytes],
) -> dict[str, Any]:
    if oid is None:
        return {"path": path, "status": "not_committed"}
    data = blobs.get(oid, b"")
    pointer = _parse_pointer(data)
    if pointer is None:
        return {"path": path, "status": "invalid_pointer", "committed_size": sizes[oid]}
    return _inspect_checkout(root, path, data, *pointer)


def build_report(repo: Path, fixtures: Sequence[str]) -> dict[str, Any]:
    if not isinstance(repo, Path):
        raise ValueError("repository must be a path")
    paths = _normalize_fixtures(fixtures)
    env = _environment()
    root, head = _snapshot(repo, env)
    entries, sizes = _tree_entries(root, env, head, paths)
    blobs = _small_blobs(root, env, sizes)
    rows = [
        _audit_fixture(root, path, entries.get(path), sizes, blobs)
        for path in paths
    ]
    findings = sum(row["status"] != "materialized" for row in rows)
    return {
        "schema": SCHEMA,
        "ok": findings == 0,
        "repo": str(root),
        "head": head,
        "fixtures_checked": len(rows),
        "findings_count": findings,
        "fixtures": rows,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = ["Repo suites LFS materialization", f"head={report['head']}"]
    lines.extend(f"{row['status']:17} {row['path']}" for row in report["fixtures"])
    lines.extend((
        f"ok={report['ok']}",
        f"fixtures_checked={report['fixtures_checked']}",
        f"findings_count={report['findings_count']}",
    ))
    return "\n".join(lines)


def _output_conflicts(out: Path, root: Path, paths: Sequence[str]) -> bool:
    resolved_out = out.resolve(strict=False)
    for path in paths:
        target = (root / path).resolve(strict=False)
        if resolved_out.is_relative_to(target):
            return True
        try:
            if out.samefile(target):
                return True
        except FileNotFoundError:
            pass
    return False


def _write_output(out: Path, report: Mapping[str, Any], payload: str) -> None:
    try:
        mode = out.lstat().st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(mode):
            raise ValueError("output must be a regular non-symlink file")
    paths = [row["path"] for row in report["fixtures"]]
    if _output_conflicts(out, Path(report["repo"]), paths):
        raise ValueError("output cannot overwrite a requested fixture")
    out.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(out, flags, 0o666)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("output must be a regular file")
        handle.truncate(0)
        handle.write(payload)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.repo, args.fixture)
        text = canon(report) if args.json else format_text(report)
        payload = text + "\n"
        if args.out is not None:
            _write_output(args.out, report, payload)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    sys.stdout.write(payload)
    return int(args.strict and not report["ok"])


def _dst_capture(argv: Sequence[str]) -> tuple[int, str, str]:
    assert len(argv) <= 64
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_pointer(data: bytes) -> str:
    digest = hashlib.sha256(data).hexdigest()
    return f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {len(data)}\n"


def _dst_seed(repo: Path) -> dict[str, str]:
    rng = random.Random(0x1F5)
    payload = rng.randbytes(257)
    corrupt = bytearray(payload)
    corrupt[rng.randrange(len(corrupt))] ^= 1
    expected = {
        "fixture/large file.bin": "materialized",
        "fixture/empty": "materialized",
        "fixture/unfetched": "unfetched_pointer",
        "fixture/short": "size_mismatch",
        "fixture/corrupt": "sha256_mismatch",
        "fixture/staged": "sha256_mismatch",
        "fixture/wrong-pointer": "size_mismatch",
        "fixture/missing": "missing",
        "fixture/malformed": "invalid_pointer",
        "fixture/untracked": "not_committed",
    }
    large = rng.randbytes(HASH_CHUNK_BYTES + 1)
    files = dict.fromkeys(expected, _dst_pointer(payload))
    del files["fixture/untracked"]
    files["fixture/large file.bin"] = _dst_pointer(large)
    files["fixture/empty"] = _dst_pointer(b"")
    files["fixture/malformed"] = _dst_pointer(payload).replace("oid sha256:", "oid md5:")
    seed_commit(repo, files, "LFS fixture pointers")
    (repo / "fixture/large file.bin").write_bytes(large)
    (repo / "fixture/empty").write_bytes(b"")
    (repo / "fixture/short").write_bytes(payload[:-1])
    (repo / "fixture/corrupt").write_bytes(corrupt)
    (repo / "fixture/missing").unlink()
    (repo / "fixture/untracked").write_bytes(payload)
    replacement = _dst_pointer(bytes(corrupt)).encode("ascii")
    (repo / "fixture/wrong-pointer").write_bytes(replacement)
    staged = repo / "fixture/staged"
    staged.write_bytes(replacement)
    run_git(["add", "--", "fixture/staged"], cwd=repo)
    staged.write_bytes(corrupt)
    return expected


def _dst_cli(root: Path, repo: Path, expected: dict[str, str]) -> None:
    assert 0 < len(expected) <= 20
    paths = tuple(sorted(expected, reverse=True))
    fixtures = tuple(arg for path in paths for arg in ("--fixture", path))
    argv = ("--repo", str(repo), *fixtures)
    target = root / "report.json"
    code, output, errors = _dst_capture((*argv, "--strict", "--json", "--out", str(target)))
    assert code == 1 and not errors
    assert target.read_bytes() == output.encode("utf-8")
    report = json.loads(output)
    assert output == canon(report) + "\n" and report["ok"] is False
    rows = report["fixtures"]
    assert [row["path"] for row in rows] == sorted(paths)
    assert {row["path"]: row["status"] for row in rows} == expected
    code, text, errors = _dst_capture(argv)
    assert code == 0 and not errors
    assert all(status in text for status in expected.values())
    healthy = ("--repo", str(repo), "--fixture", "fixture/empty", "--strict", "--json")
    code, output, errors = _dst_capture(healthy)
    assert code == 0 and not errors and json.loads(output)["ok"] is True
    code, output, errors = _dst_capture(("--help",))
    assert code == 0 and not errors and "--fixture" in output
    collision = ("--fixture", "fixture/empty", "--out", str(repo / "fixture/empty"))
    for bad in ((), ("--fixture", "../outside"), collision):
        code, output, errors = _dst_capture(("--repo", str(repo), *bad))
        assert code == 2 and not output and errors
    assert (repo / "fixture/empty").read_bytes() == b""


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as raw:
        fixture = Path(raw)
        repo = fixture / "repo"
        _dst_cli(fixture, repo, _dst_seed(repo))


if __name__ == "__main__":
    raise SystemExit(main())
