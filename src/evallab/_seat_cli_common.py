from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path


def exists_or_symlink(path: Path) -> bool:
    try:
        return path.exists() or path.is_symlink()
    except OSError:
        return False


def resolve_input(root: Path, path: Path) -> Path:
    expanded = path.expanduser()
    if expanded.is_absolute() or exists_or_symlink(expanded):
        return expanded
    candidate = root / expanded
    if exists_or_symlink(candidate):
        return candidate
    return expanded


def positive_int(raw: str) -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer value: {raw!r}") from exc
    if val < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {val}")
    return val


def nonneg_int(raw: str) -> int:
    try:
        val = int(raw, 10)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an integer: {raw!r}") from exc
    if not 0 <= val <= 2**64 - 1:
        raise argparse.ArgumentTypeError(f"must be between 0 and {2**64 - 1}: {raw!r}")
    return val


def positive_float(raw: str) -> float:
    import math

    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    if not math.isfinite(val) or val <= 0:
        raise argparse.ArgumentTypeError(f"must be finite and > 0, got {raw!r}")
    return val


def range_float(raw: str, mode: str) -> float:
    import math

    assert mode in ("nonnegative", "ratio", "alpha")
    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    valid = val >= 0 if mode == "nonnegative" else 0 <= val <= 1 if mode == "ratio" else 0 < val < 1
    if not math.isfinite(val) or not valid:
        raise argparse.ArgumentTypeError(f"invalid {mode} value: {raw!r}")
    return val


def parse_labeled_path(raw: str, root: Path) -> tuple[str | None, Path]:
    direct = resolve_input(root, Path(raw))
    if "=" in raw and not exists_or_symlink(direct):
        maybe_label, maybe_path = raw.split("=", 1)
        label_clean = maybe_label.strip()
        path_clean = maybe_path.strip()
        if label_clean and path_clean:
            cand = resolve_input(root, Path(path_clean))
            if exists_or_symlink(cand) or ("/" not in label_clean and "\\" not in label_clean):
                return label_clean, cand
    return None, direct


def resolve_arm_targets(raw_arms: Sequence[str], root: Path) -> list[str]:
    targets = []
    for raw in raw_arms:
        label, path = parse_labeled_path(raw, root)
        targets.append(f"{label}={path}" if label is not None else str(path))
    return targets
