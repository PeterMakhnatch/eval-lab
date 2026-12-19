from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import replay, replay_checkpoint

FILES = ("task.json", "events.jsonl", "repo.bundle", "reward.json")
UNSCORED = ("task.json", "events.jsonl", "repo.bundle")
SOURCE = Path("/trusted/repo_suites")
TRIAL = Path("/record")


def source_digest(root: Path, copy: Path | None = None) -> str:
    digest = hashlib.sha256()
    paths = sorted(root.glob("*.py"))
    if not 1 <= len(paths) <= 1024:
        raise ValueError("invalid package")
    for path in paths:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 << 20:
            raise ValueError("invalid module")
        data = path.read_bytes()
        digest.update(path.name.encode() + b"\0" + hashlib.sha256(data).digest())
        if copy is not None:
            (copy / path.name).write_bytes(data)
            (copy / path.name).chmod(0o444)
    return digest.hexdigest()


def _preflight(files: tuple[str, ...]) -> None:
    flags = Path("/proc/self/status").read_text().splitlines()
    assert os.geteuid() == os.getegid() == 65534 and not Path("/var/run/docker.sock").exists()
    for key, value in (("CapEff:", 0), ("CapBnd:", 0), ("NoNewPrivs:", 1), ("Seccomp:", 2)):
        assert int(next(line.split()[1] for line in flags if line.startswith(key)), 16) == value
    assert all(os.statvfs(p).f_flag & os.ST_RDONLY for p in (Path("/"), SOURCE, *(TRIAL / f for f in files)))
    assert {p.name for p in Path("/sys/class/net").iterdir()} <= {"lo"}


def verify(record: dict[str, Any], reward: replay.Reward, details: dict[str, Any]) -> str:
    failures, checks = details["failures"], details["checks"]
    record["failures"] = [item[:100] for item in failures[:24] if isinstance(item, str)]
    record["checks"] = {key[:64]: result for key, result in list(checks.items())[:32] if type(result) is bool}
    gates = details.get("gates")
    if isinstance(gates, list) and len(gates) < 24 and all(isinstance(f, str) and len(f) < 100 for f in gates):
        record["gates"] = gates
    if problem := replay._grade_issue(details):
        return problem
    if reward is None or replay._reward_value(details.get("reward")) != reward:
        return "inconsistent_verifier_outputs"
    record["replayed_reward"] = reward
    return "graded"


def main(*, inspect_timeout: bool = False) -> None:
    files = UNSCORED if inspect_timeout else FILES
    record: dict[str, Any] = {"reason": "sandbox_preflight"}
    try:
        _preflight(files)
        record["reason"] = "input_read_error"
        record["runtime"] = [sys.version.split()[0], subprocess.check_output(["git", "--version"], text=True, timeout=3).strip()]
        record["source_sha256"] = source_digest(SOURCE)
        record["files_sha256"] = {f: replay_checkpoint.file_sha256(TRIAL / f) for f in files}
        record["stored_reward"] = None if inspect_timeout else replay._stored_reward(TRIAL)
        record["reason"] = "regrade_exception"
        work = Path("/tmp/grade")
        value = replay._grade_dir(TRIAL, work)
        details = work / "verifier/details.json"
        record["reason"] = verify(record, value, json.loads(details.read_bytes())) if details.is_file() else "no_replay_reward"
    except Exception as exc:
        record["error_type"] = type(exc).__name__
    print(json.dumps(record, separators=(",", ":"), allow_nan=False))
