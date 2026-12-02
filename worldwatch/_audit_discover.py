from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from worldwatch._io import check_no_symlink_ancestors, classify_trial_dir, discover_trials
from worldwatch.model import MAX_TRIALS, InputError

_MAX_DIRS = 20_000
_MAX_DEPTH = 6


@dataclass(frozen=True, slots=True)
class ArmSpec:
    label: str
    path: Path
    jobs: tuple[Path, ...]
    mixed_jobs: bool
    trials: tuple[tuple[Path, str], ...]


def parse_target(raw: str) -> tuple[str | None, Path]:
    assert isinstance(raw, str) and raw
    if "=" in raw and not os.path.exists(raw):
        label, _, path = raw.rpartition("=")
        if label.strip() and path.strip():
            return label.strip(), Path(path.strip())
    return None, Path(raw)


def _validate_target(path: Path) -> Path:
    if not os.path.lexists(path):
        raise InputError(f"target does not exist: {path}")
    if path.is_symlink():
        raise InputError(f"target is a symlink: {path}")
    if not path.is_dir():
        raise InputError(f"target is not a directory: {path}")
    error = check_no_symlink_ancestors(path)
    if error is not None:
        raise InputError(f"unsafe target {path}: {error}")
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise InputError(f"cannot resolve target {path}: {exc}") from exc


def _check_symlink(path: Path, root: Path) -> None:
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise InputError(f"broken or unsafe symlink {path}: {exc}") from exc
    if not resolved.is_relative_to(root):
        raise InputError(f"symlink escapes target: {path} -> {resolved}")


def _validate_tree(root: Path) -> None:
    stack = [(root, 0)]
    visited = 0
    while stack:
        current, depth = stack.pop()
        visited += 1
        assert visited <= _MAX_DIRS
        try:
            entries = sorted(os.scandir(current), key=lambda entry: entry.name)
        except OSError as exc:
            raise InputError(f"cannot scan {current}: {exc}") from exc
        for entry in entries:
            path = Path(entry.path)
            if entry.is_symlink():
                _check_symlink(path, root)
            elif entry.is_dir(follow_symlinks=False) and depth < _MAX_DEPTH:
                stack.append((path, depth + 1))


def _immediate_dirs(path: Path) -> list[Path]:
    try:
        entries = sorted(os.scandir(path), key=lambda entry: entry.name)
    except OSError as exc:
        raise InputError(f"cannot scan {path}: {exc}") from exc
    return [
        Path(entry.path)
        for entry in entries
        if not entry.name.startswith(".")
        and not entry.name.endswith(".checkpoints")
        and entry.is_dir(follow_symlinks=False)
        and not entry.is_symlink()
    ]


def _job_dirs(path: Path, trials: tuple[tuple[Path, str], ...]) -> tuple[Path, ...]:
    if classify_trial_dir(path) is not None:
        return ()
    children = _immediate_dirs(path)
    if any(classify_trial_dir(child) is not None for child in children):
        return (path,)
    jobs = tuple(child for child in children if discover_trials(child))
    if jobs:
        return jobs
    return (path,) if trials else ()


def _unique_labels(specs: list[ArmSpec]) -> list[ArmSpec]:
    labels = [spec.label for spec in specs]
    if len(set(labels)) == len(labels):
        return specs
    return [
        ArmSpec(
            label=str(spec.path),
            path=spec.path,
            jobs=spec.jobs,
            mixed_jobs=spec.mixed_jobs,
            trials=spec.trials,
        )
        for spec in specs
    ]


def _split_specs(
    label: str | None,
    path: Path,
    jobs: tuple[Path, ...],
    trials: tuple[tuple[Path, str], ...],
) -> list[ArmSpec]:
    if len(jobs) <= 1 or jobs == (path,):
        return [ArmSpec(label or path.name, path, jobs, False, trials)]
    result = []
    for job in jobs:
        found = tuple(discover_trials(job))
        assert 0 < len(found) <= MAX_TRIALS
        result.append(ArmSpec(job.name, job, (job,), False, found))
    return result


def _target_specs(raw: str, split: bool) -> list[ArmSpec]:
    label, original = parse_target(raw)
    path = _validate_target(original)
    _validate_tree(path)
    found = tuple(discover_trials(path))
    if not found:
        raise InputError(f"no trials found under: {path}")
    assert len(found) <= MAX_TRIALS
    jobs = _job_dirs(path, found)
    if split:
        return _split_specs(label, path, jobs, found)
    return [ArmSpec(label or path.name, path, jobs, len(jobs) > 1, found)]


def discover_arm_specs(targets: list[str], *, split: bool) -> list[ArmSpec]:
    assert isinstance(split, bool)
    if not targets:
        raise InputError("at least one target is required")
    explicit = [label for target in targets if (label := parse_target(target)[0]) is not None]
    if len(set(explicit)) != len(explicit):
        raise InputError("duplicate explicit arm label")
    specs = [spec for target in targets for spec in _target_specs(target, split)]
    assert specs
    return _unique_labels(specs)
