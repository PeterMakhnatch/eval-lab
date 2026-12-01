from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

GENESIS = "0" * 64
ZERO_SHA = "0" * 40
GIT = (
    "git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "safe.directory=*",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.autocrlf=false",
    "-c",
    "core.excludesFile=/dev/null",
    "-c",
    "gc.auto=0",
)
SEED_NAME = "rs-seed"
SEED_EMAIL = "seed@repo-suites.invalid"
SEED_DATE = "1700000000 +0000"
ROW_KEYS = frozenset(("seq", "ts", "kind", "seat", "data", "prev_hash", "entry_hash"))
MAX_ROWS = 200_000
MAX_ROW_BYTES = 4 << 20
MAX_SEED_FILES = 2_000
MAX_PATH_CHARS = 256


def canon(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def entry_hash(row: Mapping[str, Any]) -> str:
    return sha256_text(canon({key: value for key, value in row.items() if key != "entry_hash"}))


def make_row(
    prev_hash: str, seq: int, ts: float, kind: str, seat: str | None, data: Mapping[str, Any]
) -> dict[str, Any]:
    assert len(prev_hash) == 64 and seq >= 1 and kind
    row: dict[str, Any] = {
        "seq": seq,
        "ts": round(float(ts), 3),
        "kind": kind,
        "seat": seat,
        "data": dict(data),
        "prev_hash": prev_hash,
    }
    row["entry_hash"] = entry_hash(row)
    return row


def check_row(row: Any, seq: int, prev_hash: str) -> bool:
    if not isinstance(row, dict) or set(row) != ROW_KEYS:
        return False
    if type(row["seq"]) is not int or row["seq"] != seq or not isinstance(row["data"], dict):
        return False
    if not isinstance(row["kind"], str) or not (row["seat"] is None or isinstance(row["seat"], str)):
        return False
    return row["prev_hash"] == prev_hash and row["entry_hash"] == entry_hash(row)


def read_chain(path: Path) -> tuple[list[dict[str, Any]], str]:
    rows: list[dict[str, Any]] = []
    if not path.is_file() or path.is_symlink():
        return rows, "missing"
    prev = GENESIS
    with path.open("rb") as handle:
        for seq in range(1, MAX_ROWS + 2):
            line = handle.readline(MAX_ROW_BYTES + 1)
            if not line:
                return rows, ""
            if seq > MAX_ROWS or len(line) > MAX_ROW_BYTES or not line.endswith(b"\n"):
                return rows, f"line {seq}"
            try:
                row = json.loads(line.decode("utf-8"))
            except ValueError:
                return rows, f"line {seq}"
            if not check_row(row, seq, prev):
                return rows, f"line {seq}"
            rows.append(row)
            prev = row["entry_hash"]
    return rows, "too many rows"


def normalize_claim(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PATH_CHARS:
        return None
    if raw.startswith("/") or "\\" in raw or ":" in raw:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        return None
    is_dir = raw.endswith("/")
    parts = (raw[:-1] if is_dir else raw).split("/")
    if any(part in ("", ".", "..") for part in parts) or parts[0] == ".git":
        return None
    return "/".join(parts) + ("/" if is_dir else "")


def path_owned(path: str, prefixes: Sequence[str]) -> bool:
    assert path and not path.endswith("/")
    return any(
        path.startswith(prefix) if prefix.endswith("/") else path == prefix for prefix in prefixes
    )


def paths_overlap(left: str, right: str) -> bool:
    assert left and right
    if left == right:
        return True
    return (left.endswith("/") and right.startswith(left)) or (
        right.endswith("/") and left.startswith(right)
    )


def git_env(name: str, email: str, date: str = SEED_DATE) -> dict[str, str]:
    assert name and email and date
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME=name,
        GIT_AUTHOR_EMAIL=email,
        GIT_AUTHOR_DATE=date,
        GIT_COMMITTER_NAME=name,
        GIT_COMMITTER_EMAIL=email,
        GIT_COMMITTER_DATE=date,
        LC_ALL="C",
    )
    return env


def run_git(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 120.0,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    assert len(args) > 0 and timeout > 0
    proc = subprocess.run(
        [*GIT, *args],
        cwd=cwd,
        env=dict(env) if env is not None else git_env(SEED_NAME, SEED_EMAIL),
        input=data,
        stdin=None if data is not None else subprocess.DEVNULL,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        tail = proc.stderr[-400:].decode("utf-8", "replace")
        raise RuntimeError(f"git {' '.join(args[:3])} failed ({proc.returncode}): {tail}")
    return proc


def seed_message(task: str) -> str:
    assert task
    return f"seed: {task}"


def seed_commit(repo: Path, files: Mapping[str, str], message: str) -> str:
    assert 0 < len(files) <= MAX_SEED_FILES and message
    assert not repo.exists() or not any(repo.iterdir())
    repo.mkdir(parents=True, exist_ok=True)
    env = git_env(SEED_NAME, SEED_EMAIL, SEED_DATE)
    run_git(["init", "-q", "-b", "main", str(repo)], env=env)
    for rel in sorted(files):
        assert normalize_claim(rel) == rel, f"bad seed path: {rel!r}"
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(files[rel], encoding="utf-8", newline="\n")
        target.chmod(0o755 if rel.endswith(".sh") else 0o644)
    run_git(["add", "-A", "-f", "."], cwd=repo, env=env)
    run_git(["commit", "-q", "-m", message], cwd=repo, env=env)
    sha = run_git(["rev-parse", "HEAD"], cwd=repo, env=env).stdout.decode("ascii").strip()
    assert len(sha) == 40
    return sha
