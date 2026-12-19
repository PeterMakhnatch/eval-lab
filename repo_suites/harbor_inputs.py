from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import harbor_export, harbor_v2, rt_common

Row = dict[str, Any]
SCHEMA = "repo-suites.harbor-inputs.v1"
MAX_SCAN = 2 << 30
MAX_SNAPSHOT = 512 << 20
MAX_RECEIPT = 8 << 20


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _stat(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _pair(run: Path) -> tuple[Path, tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    folder = run.lstat()
    report = harbor_export._report_path(run)
    if not stat.S_ISDIR(folder.st_mode) or report is None:
        raise ValueError("missing native run or report")
    return report, _stat(folder), _stat((run / "events.jsonl").lstat()), _stat(report.lstat())


def _read(path: Path, limit: int, expected: tuple[int, ...] | None = None) -> bytes:
    _require(path.resolve() == path and limit > 0, "linked input or scan limit")
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        before = os.fstat(f.fileno())
        _require(expected is None or _stat(before) == expected, "selected input changed before reading")
        _require(stat.S_ISREG(before.st_mode) and 0 < before.st_size <= limit, "empty or oversized input")
        raw = f.read(before.st_size + 1)
        after = os.fstat(f.fileno())
    _require(before.st_size == len(raw) == after.st_size and before.st_mtime_ns == after.st_mtime_ns
             and before.st_ctime_ns == after.st_ctime_ns, "input changed while reading")
    return raw


def _encode(body: Row) -> bytes:
    digest = rt_common.sha256_text(rt_common.canon(body))
    return (rt_common.canon(dict(body=body, sha256=digest)) + "\n").encode()


def _digest(key: Any) -> bool:
    return isinstance(key, str) and bool(re.fullmatch("[a-f0-9]{64}", key))


def _plan(raw: bytes, options: Row, limit: int) -> dict[str, str]:
    try:
        data = json.loads(raw)
        body = data["body"]
        _require(_encode(body) == raw and set(body) == {"schema", "options", "pairs", "included"}
                 and body["schema"] == SCHEMA, "invalid input receipt")
        _require(rt_common.canon(body["options"]) == rt_common.canon(options), "export options differ from the receipt")
        pairs, included = body["pairs"], body["included"]
        _require(isinstance(pairs, list) and 0 < len(pairs) <= limit, "receipt exceeds run limit or is empty")
        _require(isinstance(included, list) and 0 < len(included) <= len(pairs)
                 and all(_digest(k) for k in included) and len(set(included)) == len(included), "invalid included trials")
        plan = {}
        for pair in pairs:
            _require(isinstance(pair, list) and len(pair) == 2 and all(_digest(v) for v in pair), "invalid file pair")
            log, report = pair
            _require(log not in plan, "duplicate receipt entry")
            plan[log] = report
        return plan
    except (KeyError, TypeError, json.JSONDecodeError, UnicodeError, RecursionError, OverflowError) as exc:
        raise ValueError("invalid input receipt") from exc


def _snapshot(root: Path, candidates: list[Path], plan: dict[str, str] | None) -> dict[str, str]:
    assert 0 < len(candidates) <= harbor_export.MAX_RUNS
    found: dict[str, str] = {}
    scan, space = MAX_SCAN, MAX_SNAPSHOT
    for run in candidates:
        log = run / "events.jsonl"
        if plan is not None and not 0 < log.lstat().st_size <= harbor_v2.MAX_LOG_BYTES:
            continue
        pair = _pair(run)
        path, _, event_stat, report_stat = pair
        events = _read(log, min(scan, harbor_v2.MAX_LOG_BYTES), event_stat)
        scan -= len(events)
        key = hashlib.sha256(events).hexdigest()
        if plan is not None and key not in plan:
            continue
        _require(key not in found, "duplicate matching event log")
        report = _read(path, min(scan, harbor_export.MAX_REPORT_BYTES), report_stat)
        _require(_pair(run) == pair, "native log and report changed during capture")
        scan -= len(report)
        value = hashlib.sha256(report).hexdigest()
        _require(plan is None or value == plan[key], "report changed for a selected event log")
        space -= len(events) + len(report)
        _require(space >= 0, "selected inputs exceed the snapshot limit")
        copy = root / key
        copy.mkdir(mode=0o700)
        for name, content in (("events.jsonl", events), ("summary.json", report)):
            with (copy / name).open("xb") as f:
                f.write(content)
        found[key] = value
    _require(plan is None or found == plan, "missing or changed selected input")
    return plan if plan is not None else found


def _publish(path: Path, raw: bytes) -> None:
    assert 0 < len(raw) <= MAX_RECEIPT
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".receipt-", dir=path.parent) as tmp:
        source = Path(tmp) / "selection.json"
        with source.open("xb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.link(source, path)


def export(target: Path, out: Path, limit: int, receipt: Path, *, replay: bool, options: dict[str, bool]) -> Row:
    _require(not out.exists() and not out.is_symlink(), "use a new output folder for a pinned export")
    file = receipt.absolute()
    _require(not file.is_symlink() and file.resolve() == file and not file.is_relative_to(target)
             and not file.is_relative_to(out) and not out.is_relative_to(file), "place the receipt outside the inputs and output")
    _require(replay or not file.exists(), "use a new input receipt path")
    raw = _read(file, MAX_RECEIPT) if replay else None
    plan = _plan(raw, options, limit) if raw is not None else None
    candidates = harbor_export._discover(target, harbor_export.MAX_RUNS if replay else limit, out)
    _require(bool(candidates), "no native event and report pairs")
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".pinned-", dir=out.parent) as temp:
        stage = Path(temp)
        selected = _snapshot(stage, candidates, plan)
        paths = [stage / key for key in selected]
        summary = harbor_v2.export(paths, stage / "export", harbor_export._native_report, harbor_export.DEFAULT_EVENT_LIMIT,
                                   harbor_export.MAX_SEATS, **options)
        kept = [trial["wal_head"] for trial in summary["trials"]]
        body = dict(schema=SCHEMA, options=options, pairs=list(selected.items()), included=kept)
        data = _encode(body)
        _require(raw is None or data == raw, "included trials differ from the input receipt")
        if raw is None:
            _publish(file, data)
        _require(not out.exists() and not out.is_symlink(), "output folder appeared during export")
        (stage / "export").rename(out)
    summary["inputs_sha256"] = hashlib.sha256(data).hexdigest()
    return summary
