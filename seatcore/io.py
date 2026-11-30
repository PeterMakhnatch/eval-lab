from __future__ import annotations

import json
import math
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_READ_CHUNK = 65_536


def check_no_symlink_ancestors(path: Path, root: Path | None = None) -> str | None:
    target = Path(path)
    if ".." in target.parts:
        return f"{target.name or str(target)} contains '..'"
    if root is not None:
        base = Path(root)
        if ".." in base.parts:
            return f"{base.name or str(base)} contains '..'"
        try:
            rel_parts = target.relative_to(base).parts
        except ValueError:
            return f"{target.name} escapes root"
        cur = base
        for part in rel_parts[:-1]:
            cur = cur / part
            try:
                info = os.lstat(cur)
            except FileNotFoundError:
                return None
            except OSError as exc:
                return f"cannot stat {part}: {exc.strerror or exc}"
            if stat.S_ISLNK(info.st_mode):
                return f"{part} is a symlink"
            if not stat.S_ISDIR(info.st_mode):
                return f"{part} is not a directory"
        return None
    ancestor = target.parent
    for _ in range(64):
        if ancestor.parent == ancestor or str(ancestor) in ("", "."):
            break
        if ancestor.is_absolute() and len(ancestor.parts) <= 2:
            break
        if os.path.islink(ancestor):
            return f"{ancestor.name or str(ancestor)} is a symlink"
        ancestor = ancestor.parent
    return None


def _stat_regular_file(path: Path, root: Path | None) -> tuple[os.stat_result | None, str | None]:
    ancestor_error = check_no_symlink_ancestors(path, root=root)
    if ancestor_error is not None:
        return None, ancestor_error
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"cannot stat {path.name}: {exc.strerror or exc}"
    if stat.S_ISLNK(info.st_mode):
        return None, f"{path.name} is a symlink"
    if not stat.S_ISREG(info.st_mode):
        return None, f"{path.name} is not a regular file"
    return info, None


def _read_regular_bytes(
    path: Path, max_bytes: int, root: Path | None
) -> tuple[bytes | None, str | None]:
    assert max_bytes >= 1
    info, error = _stat_regular_file(path, root)
    if error is not None or info is None:
        return None, error
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"cannot open {path.name}: {exc.strerror or exc}"
    chunks: list[bytes] = []
    total = 0
    try:
        opened_info = os.fstat(descriptor)
        if not stat.S_ISREG(opened_info.st_mode):
            return None, f"{path.name} is not a regular file"
        if opened_info.st_size > max_bytes:
            return None, f"{path.name} exceeds {max_bytes} bytes"
        for _ in range(max_bytes // _READ_CHUNK + 4):
            wanted = max(1, min(_READ_CHUNK, max_bytes + 1 - total))
            piece = os.read(descriptor, wanted)
            if not piece:
                break
            chunks.append(piece)
            total += len(piece)
            if total > max_bytes:
                return None, f"{path.name} exceeds {max_bytes} bytes"
        return b"".join(chunks), None
    except OSError as exc:
        return None, f"cannot read {path.name}: {exc.strerror or exc}"
    finally:
        os.close(descriptor)


def read_regular_text(
    path: Path, *, max_bytes: int = 16_777_216, root: Path | None = None
) -> tuple[str | None, str | None]:
    raw, error = _read_regular_bytes(path, max_bytes, root)
    if error is not None or raw is None:
        return None, error
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, f"{path.name} is not valid UTF-8"


def read_tolerant_json_object(
    path: Path, *, max_bytes: int = 16_777_216, root: Path | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    text, error = read_regular_text(path, max_bytes=max_bytes, root=root)
    if error is not None or text is None:
        return None, error
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        return None, f"{path.name}: {type(exc).__name__}: {exc}"
    if not isinstance(data, dict):
        return None, f"{path.name}: root is not a JSON object"
    return data, None


def parse_jsonl_tolerant(
    path: Path,
    *,
    root: Path | None = None,
    max_lines: int = 200_000,
    max_bytes: int = 67_108_864,
) -> tuple[list[dict[str, Any]], int, str | None]:
    assert max_lines >= 1 and max_bytes >= 1
    text, error = read_regular_text(path, max_bytes=max_bytes, root=root)
    if error is not None:
        return [], 0, error
    if text is None:
        return [], 0, "missing"
    rows: list[dict[str, Any]] = []
    bad_lines = 0
    lines = text.splitlines()
    for line in lines[:max_lines]:
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            bad_lines += 1
            continue
        if isinstance(value, dict):
            rows.append(value)
        else:
            bad_lines += 1
    line_error = f"{path.name} exceeds {max_lines} lines" if len(lines) > max_lines else None
    return rows, bad_lines, line_error


def parse_iso_epoch(raw: Any) -> float | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        return value if math.isfinite(value) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        value = parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return value if math.isfinite(value) else None
