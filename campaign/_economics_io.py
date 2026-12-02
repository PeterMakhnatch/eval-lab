from __future__ import annotations

import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from seatcore.chain import parse_strict_json

MAX_BYTES = 16 * 1024 * 1024
MAX_NODES = 500_000
_MAX_COMPONENTS = 128
_MAX_LEDGER_LINES = 100_000
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class InputError(ValueError):
    pass


@contextmanager
def _directory(path: Path, forbidden: os.stat_result | None = None) -> Iterator[int]:
    absolute = path.absolute()
    if len(absolute.parts) > _MAX_COMPONENTS:
        raise InputError("path is too deep")
    descriptor = os.open(absolute.anchor, _DIR_FLAGS)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        if forbidden is not None:
            parent = os.dup(descriptor)
            try:
                for _ in range(_MAX_COMPONENTS):
                    here = os.fstat(parent)
                    if os.path.samestat(here, forbidden):
                        raise InputError("HTML destination is inside the input directory")
                    above = os.open("..", _DIR_FLAGS, dir_fd=parent)
                    os.close(parent)
                    parent = above
                    if os.path.samestat(here, os.fstat(parent)):
                        break
                else:
                    raise InputError("output path is too deep")
            finally:
                os.close(parent)
        yield descriptor
    finally:
        os.close(descriptor)


def input_stat(path: Path) -> os.stat_result:
    absolute = path.absolute()
    with _directory(absolute.parent) as parent:
        info = os.stat(absolute.name or ".", dir_fd=parent, follow_symlinks=False)
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise InputError("input must be a regular file or directory, not a link or special file")
    return info


def _text(path: Path) -> str:
    with _directory(path.parent) as parent:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path.name, flags, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                raise InputError(f"not a bounded regular file: {path.name}")
            data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise InputError(f"file exceeds {MAX_BYTES} bytes: {path.name}")
    return data.decode("utf-8")


def _object(text: str) -> dict[str, Any]:
    try:
        value = parse_strict_json(text, max_nodes=MAX_NODES)
    except ValueError as exc:
        raise InputError(str(exc)) from exc
    if not isinstance(value, dict):
        raise InputError("expected a JSON object")
    return value


def read_object(path: Path) -> dict[str, Any]:
    return _object(_text(path))


def read_ledger(path: Path) -> list[dict[str, Any]]:
    text = _text(path)
    if text.count("\n") + int(bool(text) and not text.endswith("\n")) > _MAX_LEDGER_LINES:
        raise InputError("too many spend ledger lines")
    return [_object(line) for line in text.split("\n") if line.strip()]


def _check_destination(parent: int, name: str, source: os.stat_result) -> None:
    try:
        target = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(target.st_mode) or target.st_nlink > 1 or os.path.samestat(target, source):
        raise InputError("HTML destination cannot be the input, a link, or a special file")


def write_html(path: Path, source: Path, text: str) -> None:
    info = input_stat(source)
    forbidden = info if stat.S_ISDIR(info.st_mode) else None
    with _directory(path.parent, forbidden) as parent:
        _check_destination(parent, path.name, info)
        name = ".economics-" + secrets.token_hex(16) + ".tmp"
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            _check_destination(parent, path.name, info)
            os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            os.unlink(name, dir_fd=parent)
            raise
