from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any

from . import builder, replay_prepare
from .rt_common import canon

SCHEMA = "repo_suites.verifier-archive.v1"
MARKER = ".repo-suites-verifier-archive"
FORMAT = (SCHEMA + "\n").encode()
MODULES = {name: f"repo_suites/{name}" for name in builder.VERIFIER_MODULES}
FILES = ("verify_config.json", "seed_repo.json", "hidden.json", "gates.py", *MODULES.values())
MAX_FILE = 1 << 20
MAX_INPUT = 4 << 20
MAX_ARCHIVE = 6 << 20
MAX_OBJECTS = 4096
MAX_STORE = 1 << 30
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
DIGEST = r"[0-9a-f]{64}"
OBJECT = re.compile(rf"{DIGEST}\.{DIGEST}\.json")
assert len(set(FILES)) == len(FILES) == 8


class ArchiveError(ValueError):
    pass


@dataclass(frozen=True)
class Anchor:
    task: str
    mode: str
    verifier_sha256: str
    verifier_archive_sha256: str

    @property
    def name(self) -> str:
        return f"{self.verifier_sha256}.{self.verifier_archive_sha256}.json"


@dataclass(frozen=True)
class Plan:
    store: Path
    tests: Path
    excluded: tuple[Path, ...]
    identity: tuple[int, int]
    anchor: Anchor


@contextlib.contextmanager
def _guard() -> Iterator[None]:
    try:
        yield
    except ArchiveError:
        raise
    except BlockingIOError:
        raise ArchiveError("Verifier store is busy. Retry after the current operation.") from None
    except (NotADirectoryError, FileNotFoundError):
        raise ArchiveError("Missing verifier input or unsafe path. Check parent directories and links.") from None
    except (OSError, TypeError, KeyError, RuntimeError, OverflowError, ValueError):
        raise ArchiveError("Cannot validate private verifier inputs. Check the store, files and trusted summary.") from None


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _absolute(path: Path) -> Path:
    full = path.absolute()
    if ".." in full.parts or len(full.parts) > 128 or len(str(full)) > 4096 or full.anchor != "/":
        raise ArchiveError("Use a bounded verifier path without parent traversal.")
    return full


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _inode(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ArchiveError("Symlink in verifier path.")
    return _identity(info)


def _disjoint(store: Path, excluded: tuple[Path, ...]) -> None:
    assert 0 < len(excluded) <= 12
    if ".git" in store.parts or MARKER in store.parts:
        raise ArchiveError("Use a dedicated verifier directory outside repository metadata.")
    parents = {_inode(parent) for parent in reversed(store.parents)}
    root = _inode(store)
    for path in (Path(__file__).resolve().parents[1], *excluded):
        other = _absolute(path.resolve())
        target = _inode(other)
        aliased = target is not None and target in parents
        if root is not None:
            aliased = aliased or root == target or any(root == _inode(p) for p in other.parents)
        if store.is_relative_to(other) or other.is_relative_to(store) or aliased:
            raise ArchiveError("Keep the verifier store outside repositories, run outputs, seat mounts and runner inputs.")


def _exists(directory: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


@contextlib.contextmanager
def _directory(path: Path, *, store: bool = False, create: bool = False) -> Iterator[int]:
    parts = _absolute(path).parts[1:]
    current = os.open("/", DIRECTORY)
    try:
        for index, name in enumerate(parts, 1):
            parent = os.fstat(current)
            if parent.st_uid not in (0, os.geteuid()) or (
                parent.st_mode & 0o022 and not (parent.st_uid == 0 and parent.st_mode & stat.S_ISVTX)
            ):
                raise ArchiveError("Unsafe verifier path owner or writable parent directory.")
            if store and (_exists(current, ".git") or _exists(current, MARKER)):
                raise ArchiveError("Keep the verifier store outside repositories and other stores.")
            if create and index == len(parts):
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o700, dir_fd=current)
            child = os.open(name, DIRECTORY, dir_fd=current)
            os.close(current)
            current = child
        info = os.fstat(current)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022 or (store and stat.S_IMODE(info.st_mode) != 0o700):
            raise ArchiveError("Use an owner-only verifier store with mode 0700 and trusted input directories.")
        yield current
    finally:
        os.close(current)


def _check_file(info: os.stat_result, maximum: int, private: bool, *, partial: bool = False) -> None:
    minimum = 0 if partial else 1
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
            or info.st_mode & 0o022 or (private and stat.S_IMODE(info.st_mode) != 0o600)
            or not minimum <= info.st_size <= maximum):
        raise ArchiveError("Unsafe verifier file. Check ownership, size, permissions and links.")


def _read(directory: int, name: str, maximum: int, *, private: bool = False) -> bytes:
    if not name or "/" in name or name in (".", ".."):
        raise ArchiveError("Invalid verifier input filename.")
    before = os.stat(name, dir_fd=directory, follow_symlinks=False)
    _check_file(before, maximum, private)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(fd)
        _check_file(opened, maximum, private)
        data = stream.read(maximum + 1)
        after = os.fstat(fd)
    if (_identity(before) != _identity(opened) or opened.st_ctime_ns != after.st_ctime_ns
            or len(data) != opened.st_size):
        raise ArchiveError("Verifier file changed during read.")
    return data


def _publish(directory: int, name: str, data: bytes) -> None:
    assert name == MARKER or OBJECT.fullmatch(name)
    assert 0 < len(data) <= MAX_ARCHIVE
    temp = f".partial-{secrets.token_hex(16)}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            if stream.write(data) != len(data):
                raise ArchiveError("Incomplete verifier archive write.")
            stream.flush()
            os.fsync(fd)
        os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=directory)
    os.fsync(directory)


def _inventory(directory: int, create: bool) -> tuple[int, int]:
    with os.scandir(directory) as entries:
        names = {entry.name for entry in islice(entries, MAX_OBJECTS + 2)}
    if not names and create:
        _publish(directory, MARKER, FORMAT)
        return 0, 0
    if MARKER not in names or _read(directory, MARKER, len(FORMAT), private=True) != FORMAT:
        raise ArchiveError("Use a new, empty private directory or an initialized verifier store.")
    names.remove(MARKER)
    if len(names) > MAX_OBJECTS:
        raise ArchiveError("Verifier store has too many files.")
    total = 0
    for name in names:
        partial = re.fullmatch(r"\.partial-[0-9a-f]{32}", name) is not None
        if not partial and not OBJECT.fullmatch(name):
            raise ArchiveError("Unrelated files in the verifier store.")
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        _check_file(info, MAX_ARCHIVE, True, partial=partial)
        total += info.st_size
    if total > MAX_STORE:
        raise ArchiveError("Verifier store exceeds its byte limit.")
    return len(names), total


@contextlib.contextmanager
def _store(path: Path, *, create: bool = False, plan: Plan | None = None, write: bool = False) -> Iterator[int]:
    if plan:
        _disjoint(path, plan.excluded)
    with _directory(path, store=True, create=create) as fd:
        if plan and _identity(os.fstat(fd)) != plan.identity:
            raise ArchiveError("Verifier store changed after preparation.")
        lock = fcntl.LOCK_EX if create or write else fcntl.LOCK_SH
        fcntl.flock(fd, lock | fcntl.LOCK_NB)
        yield fd


def _object(fd: int, anchor: Anchor, *, preflight: int = 0, publish: bytes | None = None) -> bytes | None:
    count, total = _inventory(fd, preflight > 0)
    if not _exists(fd, anchor.name):
        if not preflight and publish is None:
            raise ArchiveError("Missing verifier archive for this trusted summary.")
        size = len(publish) if publish is not None else preflight
        if count >= MAX_OBJECTS or total + size > MAX_STORE:
            raise ArchiveError("Verifier store is full. Use a new private store.")
        if publish is None:
            return None
        _publish(fd, anchor.name, publish)
    data = _read(fd, anchor.name, MAX_ARCHIVE, private=True)
    if _digest(data) != anchor.verifier_archive_sha256:
        raise ArchiveError("Verifier archive bytes differ from the trusted digest.")
    return data


def _nonfinite(_: str) -> None:
    raise ArchiveError("Nonfinite value in verifier JSON.")


def _json(data: bytes) -> dict[str, Any]:
    value = json.loads(data.decode("utf-8"), object_pairs_hook=replay_prepare.unique_fields, parse_constant=_nonfinite)
    if not isinstance(value, dict):
        raise ArchiveError("Expected a verifier JSON object.")
    return value


def _encode(raw: dict[str, bytes]) -> tuple[Anchor, bytes]:
    if (set(raw) != set(FILES) or sum(map(len, raw.values())) > MAX_INPUT
            or any(not 0 < len(data) <= MAX_FILE or re.search(rb"st-[0-9a-f]{40}", data) for data in raw.values())):
        raise ArchiveError("Invalid verifier file set, size or seat token.")
    config = _json(raw["verify_config.json"])
    modules = {name: _digest(raw[path]) for name, path in MODULES.items()}
    fingerprint = builder.verifier_inputs_sha256(
        modules, config, _json(raw["seed_repo.json"]), _json(raw["hidden.json"]), raw["gates.py"].decode("utf-8"),
    )
    files = {path: {"sha256": _digest(data), "base64": base64.b64encode(data).decode("ascii")} for path, data in raw.items()}
    encoded = (canon({"schema": SCHEMA, "verifier_sha256": fingerprint, "files": files}) + "\n").encode()
    assert len(encoded) <= MAX_ARCHIVE
    return Anchor(config["task"], config["mode"], fingerprint, _digest(encoded)), encoded


def _staged(tests: Path) -> tuple[Anchor, bytes]:
    with _directory(tests) as fd:
        raw = {name: _read(fd, name, MAX_FILE) for name in FILES if "/" not in name}
        child = os.open("repo_suites", DIRECTORY, dir_fd=fd)
        try:
            info = os.fstat(child)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                raise ArchiveError("Unsafe verifier module directory.")
            raw.update({path: _read(child, name, MAX_FILE) for name, path in MODULES.items()})
        finally:
            os.close(child)
    return _encode(raw)


def prepare(store: Path, tests: Path, expected: dict[str, str], excluded: tuple[Path, ...]) -> Plan:
    with _guard():
        store = _absolute(store)
        excluded = (tests, *excluded)
        _disjoint(store, excluded)
        anchor, data = _staged(tests)
        if (anchor.task, anchor.mode, anchor.verifier_sha256) != (expected["task"], expected["mode"], expected["verifier_sha256"]):
            raise ArchiveError("Staged verifier inputs disagree with the requested task.")
        with _store(store, create=True) as fd:
            _object(fd, anchor, preflight=len(data))
            return Plan(store, tests, excluded, _identity(os.fstat(fd)), anchor)


def _unchanged(plan: Plan) -> bytes:
    anchor, data = _staged(plan.tests)
    if anchor != plan.anchor:
        raise ArchiveError("Staged verifier inputs changed after preparation.")
    return data


def capture(plan: Plan) -> str:
    with _guard():
        data = _unchanged(plan)
        with _store(plan.store, plan=plan, write=True) as fd:
            _object(fd, plan.anchor, publish=data)
        return plan.anchor.verifier_sha256


def require_existing(plan: Plan) -> None:
    with _guard(), _store(plan.store, plan=plan) as fd:
        _object(fd, plan.anchor)


def receipt(plan: Plan, container: str) -> dict[str, str]:
    from . import docker_smoke

    with _guard():
        _unchanged(plan)
        require_existing(plan)
    result = {"verifier_archive_sha256": plan.anchor.verifier_archive_sha256}
    try:
        image = docker_smoke._run(["docker", "container", "inspect", "--format", "{{.Image}}", container],
                                  timeout=10.0, check=False)
    except (OSError, RuntimeError, subprocess.SubprocessError, UnicodeError):
        return result
    if image.returncode == 0 and re.fullmatch(rf"sha256:{DIGEST}", image.stdout.strip()):
        result["verifier_image_sha256"] = image.stdout.strip()
    return result


def _trusted(summary: Path) -> Anchor:
    with _directory(summary.parent) as fd:
        obj = _json(_read(fd, summary.name, replay_prepare.LIMITS["summary.json"]))
    for key in ("verifier_sha256", "verifier_archive_sha256"):
        if not isinstance(obj.get(key), str) or not re.fullmatch(DIGEST, obj[key]):
            raise ArchiveError("Trusted summary lacks valid verifier and archive digests.")
    if not all(isinstance(obj.get(key), str) and obj[key] for key in ("task", "mode")):
        raise ArchiveError("Trusted summary lacks a task or mode.")
    return Anchor(obj["task"], obj["mode"], obj["verifier_sha256"], obj["verifier_archive_sha256"])


def verify(store: Path, summary: Path) -> dict[str, Any]:
    with _guard():
        store, summary = _absolute(store), _absolute(summary)
        _disjoint(store, (summary,))
        expected = _trusted(summary)
        with _store(store) as fd:
            data = _object(fd, expected)
        assert data is not None
        files = _json(data)["files"]
        if not isinstance(files, dict) or set(files) != set(FILES):
            raise ArchiveError("Wrong verifier archive file set.")
        raw = {name: base64.b64decode(files[name]["base64"], validate=True) for name in FILES}
        actual, encoded = _encode(raw)
        if expected != actual or data != encoded:
            raise ArchiveError("Verifier file hashes, task or fingerprint disagree with the trusted summary.")
        return {"schema": "repo_suites.verifier-archive-check.v1", "status": "verified", "files": len(raw),
                "bytes": sum(map(len, raw.values())), "verifier_sha256": actual.verifier_sha256,
                "verifier_archive_sha256": actual.verifier_archive_sha256}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m repo_suites verifier-archive",
                                     description="Check private verifier bytes against a trusted run summary without running code.")
    parser.add_argument("--store", type=Path, required=True, help="dedicated private verifier directory")
    parser.add_argument("--summary", type=Path, required=True, help="trusted original run summary.json outside the store")
    parser.add_argument("--json", action="store_true", help="print a machine-readable receipt")
    args = parser.parse_args(argv)
    try:
        result = verify(args.store, args.summary)
    except ArchiveError as exc:
        if not args.json:
            raise
        print(canon({"status": "unverified", "error": str(exc)}))
        return 2
    print(canon(result) if args.json else f"Verified {result['files']} files for verifier {result['verifier_sha256']}.")
    return 0


def run_dst(root: Path) -> None:
    from . import _sim_verifier_archive

    _sim_verifier_archive.run_dst(root)
