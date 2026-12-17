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


def _preflight() -> None:
    flags = Path("/proc/self/status").read_text().splitlines()
    assert os.geteuid() == os.getegid() == 65534 and not Path("/var/run/docker.sock").exists()
    for key, value in (("CapEff:", 0), ("CapBnd:", 0), ("NoNewPrivs:", 1), ("Seccomp:", 2)):
        assert int(next(line.split()[1] for line in flags if line.startswith(key)), 16) == value
    assert all(os.statvfs(p).f_flag & os.ST_RDONLY for p in (Path("/"), SOURCE, *(TRIAL / f for f in FILES)))
    assert {p.name for p in Path("/sys/class/net").iterdir()} <= {"lo"}


def verify(record: dict[str, Any], reward: replay.Reward, details: dict[str, Any]) -> str:
    failures, checks = details["failures"], details["checks"]
    record["failures"] = [item[:100] for item in failures[:24] if isinstance(item, str)]
    record["checks"] = {key[:64]: result for key, result in list(checks.items())[:32] if type(result) is bool}
    if details.get("error") or "verifier_exception" in failures:
        return "verifier_error"
    if not details.get("chain_ok") or not details.get("closed"):
        return "invalid_or_open_event_chain"
    if any(code in failures for code in ("snapshot_mismatch", "base_mismatch")):
        return "evidence_mismatch"
    if reward is None or replay._reward_value(details.get("reward")) != reward:
        return "inconsistent_verifier_outputs"
    record["replayed_reward"] = reward
    return "graded"


def main() -> None:
    record: dict[str, Any] = {"reason": "sandbox_preflight"}
    try:
        _preflight()
        record["reason"] = "input_read_error"
        record["runtime"] = [sys.version.split()[0], subprocess.check_output(["git", "--version"], text=True, timeout=3).strip()]
        record["source_sha256"] = source_digest(SOURCE)
        record["files_sha256"] = {f: replay_checkpoint.file_sha256(TRIAL / f) for f in FILES}
        record["stored_reward"] = replay._stored_reward(TRIAL)
        record["reason"] = "regrade_exception"
        work = Path("/tmp/grade")
        value = replay._grade_dir(TRIAL, work)
        if value is None:
            record["reason"] = "no_replay_reward"
        else:
            details = json.loads((work / "verifier/details.json").read_bytes())
            record["reason"] = verify(record, value, details)
    except Exception as exc:
        record["error_type"] = type(exc).__name__
    print(json.dumps(record, separators=(",", ":"), allow_nan=False))
