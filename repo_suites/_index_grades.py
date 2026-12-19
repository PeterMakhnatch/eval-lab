from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

from . import replay, replay_prepare, rt_common

Row = dict[str, Any]
_COUNTS = ("saved_pass", "saved_fail", "unscored", "unverified")
_MATCH = ("task", "mode", "failures", "gates", "checks", "chain_ok", "error")


class _Invalid(ValueError):
    pass


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise _Invalid(reason)


def _object(raw: bytes) -> Row:
    value = json.loads(raw, object_pairs_hook=replay_prepare.unique_fields)
    _require(isinstance(value, dict), "invalid_metadata")
    return value


def _chain(path: Path, summary: Row) -> tuple[str, Row]:
    _require(not path.is_symlink() and path.is_file(), "missing_chain")
    limit = replay_prepare.LIMITS["events.jsonl"]
    _require(0 < path.stat().st_size <= limit, "invalid_chain")
    head = rt_common.GENESIS
    closed: Row | None = None
    with path.open("rb") as stream:
        for seq in range(1, rt_common.MAX_ROWS + 2):
            line = stream.readline(rt_common.MAX_ROW_BYTES + 1)
            if not line:
                break
            _require(seq <= rt_common.MAX_ROWS and stream.tell() <= limit, "invalid_chain")
            _require(len(line) <= rt_common.MAX_ROW_BYTES and line.endswith(b"\n"), "invalid_chain")
            row = _object(line)
            _require(rt_common.check_row(row, seq, head) and closed is None, "invalid_chain")
            head = row["entry_hash"]
            if seq == 1:
                _require(row["kind"] == "world_started", "invalid_chain")
                start = row["data"]
                _require(all(start.get(k) == summary[k] for k in ("mode", "task")), "source_mismatch")
                replay_prepare.recorded_orchestration(summary, start)
            elif row["kind"] == "world_closed":
                closed = row["data"]
            else:
                _require(row["kind"] != "world_started", "invalid_chain")
    if closed is None:
        raise _Invalid("open_chain")
    return head, closed


def _bundle_refs(path: Path, closed: Row) -> None:
    _require(not path.is_symlink() and path.is_file(), "missing_bundle")
    raw = replay_prepare._bounded_read(path, replay_prepare.LIMITS["repo.bundle"])
    cut = raw.find(b"\n\n", 0, 65536)
    _require(cut > 0, "invalid_bundle")
    header, pack = raw[:cut], memoryview(raw)[cut + 2:]
    _require(len(pack) > 32 and pack[:8] == b"PACK\x00\x00\x00\x02", "invalid_bundle")
    _require(hashlib.sha1(pack[:-20]).digest() == pack[-20:], "invalid_bundle")
    lines = header.splitlines()
    _require(2 <= len(lines) <= 256 and lines[0] == b"# v2 git bundle", "invalid_bundle")
    refs = {}
    for line in lines[1:]:
        oid, name = line.decode("ascii").split(" ", 1)
        _require(name not in refs and bool(re.fullmatch("[0-9a-f]{40}", oid)), "invalid_bundle")
        refs[name] = oid
    tip = refs.pop("HEAD", None)
    _require("refs/heads/main" in refs and refs == closed.get("refs"), "bundle_refs_mismatch")
    _require(tip is None or tip == refs["refs/heads/main"], "bundle_refs_mismatch")


def _grade(folder: Path, summary: Row) -> int:
    read = replay_prepare._bounded_read
    details = _object(read(folder / "details.json", replay_prepare.LIMITS["summary.json"]))
    reward = _object(read(folder / "reward.json", replay_prepare.LIMITS["reward.json"]))
    value = replay._reward_value(summary.get("reward"))
    if value is None or not all(replay._reward_value(r.get("reward")) == value for r in (details, reward)):
        raise _Invalid("reward_mismatch")
    _require(all(details[k] == summary[k] for k in _MATCH), "details_mismatch")
    _require(details["closed"] is True and summary["chain_ok"] is True, "invalid_chain")
    _require(details["chain_ok"] is True and details["error"] is None and not details.get("tamper"), "verifier_error")
    _require(summary.get("verifier_error", False) is False, "verifier_error")
    _require(not replay_prepare._verification_failed(details) and not replay._grade_issue(details), "verifier_error")
    checks = summary["checks"]
    _require(isinstance(checks, dict) and bool(checks) and all(type(v) is bool for v in checks.values()), "invalid_checks")
    _require(all(type(v) is bool for v in details["checks"].values()), "invalid_checks")
    _require(isinstance(summary["gates"], list) and all(isinstance(g, str) for g in summary["gates"]), "invalid_gates")
    passed = not details["failures"] and not details["gates"] and all(checks.values())
    _require(value == int(passed), "reward_mismatch")
    return int(value)


def _inspect(finding: Row, keys: Row) -> Row:
    folder = Path(finding["path"])
    _require(folder.resolve() == folder and not os.path.lexists(folder / "result.json"), "unsupported_source")
    path = folder / "summary.json"
    data = replay_prepare._bounded_read(path, replay_prepare.LIMITS["summary.json"])
    summary = _object(data)
    label = keys["label"]
    run_id = summary.get("run_id")
    if isinstance(run_id, str) and run_id.strip():
        keys["run_id"] = run_id
    _require(summary["label"] == folder.name == label, "label_mismatch")
    _require("run_id" in keys, "missing_run_id")
    if "reward" in summary and summary["reward"] is None:
        _require(not os.path.lexists(folder / "reward.json") and not os.path.lexists(folder / "details.json"), "partial_grade")
        return {"status": "unscored"}
    _require(isinstance(summary["task"], str) and bool(summary["task"]), "source_mismatch")
    _require(summary["mode"] in ("team", "solo", "silent"), "source_mismatch")
    head, closed = _chain(folder / "events.jsonl", summary)
    keys.update(wal_head=head, run_key=rt_common.sha256_text(f"{label}|{head}")[:24])
    _bundle_refs(folder / "repo.bundle", closed)
    saved = _grade(folder, summary)
    digest = summary.get("verifier_sha256")
    if digest is not None:
        _require(isinstance(digest, str) and bool(re.fullmatch("[0-9a-f]{64}", digest)), "invalid_verifier_digest")
    return {
        "status": "saved_pass" if saved else "saved_fail", "summary_sha256": hashlib.sha256(data).hexdigest(),
        "run_key": keys["run_key"], "verifier_sha256": digest,
    }


def classify(index: list[Row], findings: list[Row]) -> Row:
    assert len(index) <= 100_000
    fields = ("label", "run_id", "wal_head", "run_key")
    seen = Counter((k, r[k]) for r in index for k in fields if r.get(k))
    candidates = []
    for finding in findings:
        if finding["code"] != "unindexed_on_disk":
            continue
        keys = {"label": finding["label"]}
        try:
            grade = _inspect(finding, keys)
        except _Invalid as exc:
            grade = {"status": "unverified", "reason": str(exc)}
        except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
            grade = {"status": "unverified", "reason": "invalid_or_missing_evidence"}
        seen.update(keys.items())
        candidates.append((finding, keys, grade))
    counts = dict.fromkeys(_COUNTS, 0)
    for finding, keys, grade in candidates:
        if any(seen[pair] > 1 for pair in keys.items()):
            grade = {"status": "unverified", "reason": "identity_collision"}
        finding["grade"] = grade
        counts[grade["status"]] += 1
    assert sum(counts.values()) == len(candidates)
    return counts
