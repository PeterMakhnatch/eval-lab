from __future__ import annotations

import os
import stat
from pathlib import Path

MAX_INPUT = 16 << 20


def _need(ok: object) -> None:
    if not ok:
        raise ValueError("invalid or changing input file")


def read_snapshot(path: Path) -> bytes:
    before = path.lstat()
    _need(stat.S_ISREG(before.st_mode) and before.st_size <= MAX_INPUT)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        current = os.fstat(stream.fileno())
        _need(os.path.samestat(before, current) and before.st_ctime_ns == current.st_ctime_ns)
        data = stream.read(MAX_INPUT + 1)
        _need(len(data) == before.st_size and os.fstat(stream.fileno()).st_ctime_ns == current.st_ctime_ns)
    return data
