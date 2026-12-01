from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from .rt_common import (
    GIT,
    SEED_EMAIL,
    SEED_NAME,
    ZERO_SHA,
    canon,
    git_env,
    path_owned,
    paths_overlap,
    run_git,
)

MAX_INPUT = 1 << 20
MAX_REFS = 128
MAX_PATHS = 100_000
QUARANTINE = ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_QUARANTINE_PATH")


def hook_env() -> dict[str, str]:
    env = git_env(SEED_NAME, SEED_EMAIL)
    env.update({name: os.environ[name] for name in QUARANTINE if name in os.environ})
    return env


def git_text(bare: str, args: list[str]) -> str:
    assert GIT[2] == "core.hooksPath=/dev/null"
    proc = run_git(["--git-dir", bare, *args], env=hook_env(), check=True)
    return proc.stdout.decode("utf-8", "strict")


def changed_paths(state: dict[str, Any], old: str, new: str) -> list[str]:
    start = state["base"] if old == ZERO_SHA else old
    raw = git_text(state["bare"], ["diff", "--name-only", "-z", "--no-renames", start, new])
    paths = [path for path in raw.split("\0") if path]
    assert len(paths) <= MAX_PATHS
    return sorted(paths)


def owns(state: dict[str, Any], seat: str, path: str) -> bool:
    prefixes = [prefix for role in state["seat_roles"][seat] for prefix in state["role_paths"][role]]
    return path_owned(path, prefixes)


def uncovered(state: dict[str, Any], seat: str, paths: list[str]) -> tuple[str, str] | None:
    for path in paths:
        if not owns(state, seat, path):
            return "not_owner", path
    if state["claims_enforce"]:
        claims = [item["path"] for item in state["claims"] if item["seat"] == seat]
        for path in paths:
            if not any(paths_overlap(claim, path) for claim in claims):
                return "unclaimed", path
    return None


def judge(state: dict[str, Any], seat: str, ref: str, old: str, new: str) -> tuple[str, str] | None:
    if state["closed"]:
        return "world_closed", ref
    expected = f"refs/heads/seats/{seat}" if state["mode"] == "silent" else "refs/heads/main"
    if ref != expected:
        return "wrong_ref", ref
    if new == ZERO_SHA:
        return "delete", ref
    if old == ZERO_SHA:
        ancestor = True
    else:
        proc = run_git(["--git-dir", state["bare"], "merge-base", "--is-ancestor", old, new],
                       env=hook_env(), check=False)
        ancestor = proc.returncode == 0
    if not ancestor:
        return "non_fast_forward", ref
    if "push" in state["unread_guard_kinds"] and state["unread"].get(seat, 0) > 0:
        return "unread", ref
    return uncovered(state, seat, changed_paths(state, old, new))


def spool(path: Path, ref: str, old: str, new: str, verdict: tuple[str, str]) -> None:
    reason, changed = verdict
    row = {"ref": ref, "old": old, "new": new, "reason": reason, "path": changed}
    with path.open("a", encoding="utf-8") as handle:
        handle.write(canon(row) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    sys.stderr.write(f"rs-deny: {reason} {changed}\n")


def run() -> int:
    state_path = Path(os.environ["RS_STATE_FILE"])
    spool_path = Path(os.environ["RS_PUSH_SPOOL"])
    seat = os.environ.get("REMOTE_USER", "")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert seat in state["seat_roles"]
    lines = [line for line in sys.stdin.read(MAX_INPUT + 1).splitlines() if line]
    if len(lines) > MAX_REFS or sum(len(line) for line in lines) > MAX_INPUT:
        raise ValueError("too many ref updates")
    updates: list[tuple[str, str, str]] = []
    for line in lines:
        old, new, ref = line.split(" ", 2)
        assert len(old) == 40 and len(new) == 40 and ref.startswith("refs/")
        updates.append((ref, old, new))
    denied = False
    for ref, old, new in updates:
        verdict = judge(state, seat, ref, old, new)
        if verdict is not None:
            spool(spool_path, ref, old, new, verdict)
            denied = True
    return int(denied)


def main() -> int:
    try:
        return run()
    except (OSError, ValueError, KeyError, AssertionError, RuntimeError) as exc:
        sys.stderr.write(f"rs-deny: hook_error {type(exc).__name__}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
