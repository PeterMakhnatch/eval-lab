from __future__ import annotations

import argparse
import json
import random
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import replay, spec
from .rt_common import canon, sha256_text

MAX_ROWS, MAX_LINE, MAX_BYTES = 10_000, 64 << 10, 32 << 20
SIDES = ("before", "after")
CELLS = ("00", "01", "10", "11")
DIGEST = re.compile(r"[0-9a-f]{64}")
Row = dict[str, Any]
Key = tuple[str, str]


def _object(pairs: list[tuple[str, Any]]) -> Row:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _read(path: Path) -> Iterator[Row]:
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError(f"{path}: expected a regular file up to {MAX_BYTES} bytes")
    total = 0
    with path.open("rb") as handle:
        for n in range(1, MAX_ROWS + 2):
            line = handle.readline(MAX_LINE + 1)
            if not line:
                return
            total += len(line)
            if n > MAX_ROWS or len(line) > MAX_LINE or total > MAX_BYTES:
                raise ValueError(f"{path}:{n}: receipt input limit exceeded")
            try:
                row = json.loads(line.decode("utf-8"), object_pairs_hook=_object)
                if not isinstance(row, dict):
                    raise ValueError("expected a JSON object")
            except (ValueError, RecursionError) as exc:
                raise ValueError(f"{path}:{n}: invalid receipt JSON: {exc}") from exc
            yield row


def _group(row: Row) -> Key:
    task, mode = row.get("task"), row.get("mode")
    return (task if isinstance(task, str) and spec.TASK_RE.fullmatch(task) else "?",
            mode if isinstance(mode, str) and mode in spec.MODES else "?")


def _digest(value: Any) -> bool:
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def _key(row: Row) -> Key | None:
    files = row.get("files_sha256")
    if not isinstance(files, dict):
        return None
    events, bundle = files.get("events.jsonl"), files.get("repo.bundle")
    return (events, bundle) if _digest(events) and _digest(bundle) else None


def _problem(row: Row) -> str:
    if row.get("status") == "unmeasured":
        return "unmeasured" if row.get("replayed_reward") is None else "inconsistent_status"
    stored = replay._reward_value(row.get("stored_reward"))
    scored = replay._reward_value(row.get("replayed_reward"))
    if stored is None or scored is None:
        return "invalid_reward"
    if row.get("status") != ("match" if stored == scored else "mismatch"):
        return "inconsistent_status"
    if type(row.get("schema")) is not int or row["schema"] != 1 or "?" in _group(row):
        return "invalid_receipt"
    required = ("event_head", "summary_sha256", "config_sha256", "source_sha256", "current_verifier_sha256")
    if not all(_digest(row.get(k)) for k in required):
        return "invalid_provenance"
    if not isinstance(row.get("base"), str) or not re.fullmatch("[0-9a-f]{40}", row["base"]):
        return "invalid_provenance"
    if not all(_digest(row["files_sha256"].get(k)) for k in ("task.json", "reward.json")):
        return "invalid_provenance"
    runtime, image = row.get("runtime"), row.get("image")
    if not isinstance(image, str) or not re.fullmatch("sha256:[0-9a-f]{64}", image):
        return "invalid_runtime"
    if not isinstance(runtime, list) or len(runtime) != 2 or not all(
        isinstance(v, str) and 0 < len(v) <= 128 and v.isprintable() and v.strip() for v in runtime
    ):
        return "invalid_runtime"
    return ""


def _difference(a: Row, b: Row) -> str:
    if _group(a) != _group(b):
        return "task_or_mode_changed"
    if a["image"] != b["image"] or a["runtime"] != b["runtime"]:
        return "runtime_changed"
    if a["files_sha256"]["reward.json"] != b["files_sha256"]["reward.json"]:
        return "recorded_reward_changed"
    for key in ("stored_reward", "event_head", "base", "config_sha256", "summary_sha256"):
        if a[key] != b[key]:
            return key + "_changed"
    return ""


@dataclass
class Counts:
    transitions: Counter[str] = field(default_factory=Counter)
    excluded: dict[str, Counter[str]] = field(default_factory=lambda: {s: Counter() for s in SIDES})

    def report(self) -> Row:
        paired = sum(self.transitions.values())
        return {
            **{s: paired + sum(self.excluded[s].values()) for s in SIDES},
            "paired": paired,
            "transitions": {cell: self.transitions[cell] for cell in CELLS},
            "excluded": {s: dict(sorted(self.excluded[s].items())) for s in SIDES},
        }


def compare(before: Path, after: Path) -> Row:
    total, groups = Counts(), defaultdict(Counts)
    index: dict[Key, dict[str, list[Row]]] = defaultdict(lambda: {s: [] for s in SIDES})

    def exclude(row: Row, side: str, why: str) -> None:
        assert why and side in SIDES
        total.excluded[side][why] += 1
        groups[_group(row)].excluded[side][why] += 1

    for side, path in zip(SIDES, (before, after), strict=True):
        for row in _read(path):
            key = _key(row)
            if key is not None:
                index[key][side].append(row)
            else:
                exclude(row, side, "unmeasured" if row.get("status") == "unmeasured" else "invalid_evidence")
    pairs = []
    for slots in index.values():
        if any(len(rows) != 1 for rows in slots.values()):
            duplicate = any(len(rows) > 1 for rows in slots.values())
            for side, rows in slots.items():
                for row in rows:
                    why = "duplicate_evidence" if duplicate else _problem(row) or "missing_or_changed_evidence"
                    exclude(row, side, why)
            continue
        a, b = slots["before"][0], slots["after"][0]
        left, right = _problem(a), _problem(b)
        if left or right:
            exclude(a, "before", left or "other_" + right)
            exclude(b, "after", right or "other_" + left)
            continue
        if why := _difference(a, b):
            exclude(a, "before", why)
            exclude(b, "after", why)
            continue
        pairs.append((a, b))
    runtimes = {(a["image"], *a["runtime"]) for a, _ in pairs}
    for a, b in pairs:
        if len(runtimes) > 1:
            exclude(a, "before", "mixed_runtimes")
            exclude(b, "after", "mixed_runtimes")
            continue
        cell = f"{int(a['replayed_reward'])}{int(b['replayed_reward'])}"
        assert cell in CELLS
        total.transitions[cell] += 1
        groups[_group(a)].transitions[cell] += 1
    results = [{"task": task, "mode": mode, **groups[task, mode].report()} for task, mode in sorted(groups)]
    counts = total.report()
    assert all(sum(row[k] for row in results) == counts[k] for k in (*SIDES, "paired"))
    return {"schema": 1, "total": counts, "by_task_mode": results}


def _text(report: Row) -> str:
    lines = ["Scores read before then after. 01 means a change from 0 to 1.",
             "before after paired    00    01    10    11  task / mode"]
    for row in [report["total"], *report["by_task_mode"]]:
        label = f"{row['task']} / {row['mode']}" if "task" in row else "total"
        cells = "".join(f"{row['transitions'][k]:6}" for k in CELLS)
        lines.append(f"{row['before']:6}{row['after']:6}{row['paired']:7}{cells}  {label}")
        for side in SIDES:
            if reasons := row["excluded"][side]:
                why = ", ".join(f"{k}={v}" for k, v in reasons.items())
                lines.append(f"  Excluded {side}  {why}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites regrade-diff",
        description="Compare replayed scores from two JSONL files, one regrade --json receipt per line.",
        epilog="Pairs require the same event file, bundle, task, mode, recorded evidence and runtime. "
               "Verifier inputs may change. Counts exclude duplicate or unmeasured receipts. "
               "01 means before 0 and after 1. Exit 0 with pairs, 2 with none or invalid input. "
               "Limits per file are 10,000 receipts, 64 KiB per line and 32 MiB total.",
    )
    parser.add_argument("before", type=Path, metavar="BEFORE.jsonl", help="receipts from the earlier verifier")
    parser.add_argument("after", type=Path, metavar="AFTER.jsonl", help="receipts from the later verifier")
    parser.add_argument("--json", action="store_true", help="print totals, task and mode counts, and exclusions as JSON")
    args = parser.parse_args(argv)
    report = compare(args.before, args.after)
    print(canon(report) if args.json else _text(report))
    return 0 if report["total"]["paired"] else 2


def _receipt(i: int, score: int, version: str) -> Row:
    event = sha256_text(f"event-{i // 2}")
    bundle = sha256_text(f"bundle-{i}")
    digest = sha256_text(version)
    return {
        "schema": 1, "trial": version, "task": "example-task", "mode": ("team", "solo")[i % 2],
        "image": "sha256:" + "c" * 64, "runtime": ["3.12.8", "git version 2.39.5"],
        "event_head": event, "base": "b" * 40, "summary_sha256": event, "config_sha256": event,
        "current_verifier_sha256": digest, "source_sha256": digest,
        "files_sha256": {"events.jsonl": event, "repo.bundle": bundle, "task.json": digest, "reward.json": event},
        "stored_reward": 1, "replayed_reward": score, "status": "match" if score == 1 else "mismatch",
    }


def _simulate(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    before, after = root / "a.jsonl", root / "b.jsonl"

    def write(path: Path, rows: list[Row]) -> None:
        shuffled = rng.sample(rows, len(rows))
        path.write_text("".join(canon(row) + "\n" for row in shuffled), encoding="utf-8")

    a = [_receipt(i, i // 2, "old") for i in range(4)]
    b = [_receipt(i, i % 2, "new") for i in range(4)]
    write(before, a)
    write(after, b)
    good = compare(before, after)
    assert good["total"]["transitions"] == dict.fromkeys(CELLS, 1)
    assert [item["paired"] for item in good["by_task_mode"]] == [2, 2]
    assert "example-task / team" in _text(good)
    for change, reason in [
        ({"replayed_reward": True}, "invalid_reward"),
        ({"replayed_reward": None, "status": "unmeasured"}, "unmeasured"),
        ({"status": "match"}, "inconsistent_status"),
        ({"event_head": "a" * 64}, "event_head_changed"),
        ({"image": "sha256:" + "d" * 64}, "runtime_changed"),
        ({"runtime": ["3.13", "git version 2"]}, "runtime_changed"),
        ({"files_sha256": {}}, "invalid_evidence"),
        ({"mode": "solo"}, "task_or_mode_changed"),
        ({"task": "different"}, "task_or_mode_changed"),
        ({"summary_sha256": "f" * 64}, "summary_sha256_changed"),
        ({"files_sha256": {**b[0]["files_sha256"], "repo.bundle": "a" * 64}}, "missing_or_changed_evidence"),
    ]:
        write(after, [{**b[0], "trial": a[0]["trial"], **change}, *b[1:]])
        result = compare(before, after)["total"]
        assert result["paired"] == 3 and result["transitions"]["00"] == 0, (seed, reason)
        assert result["excluded"]["after"] == {reason: 1}, (seed, reason)
    write(after, [*b, {**b[0], "status": "unmeasured", "replayed_reward": None}])
    duplicate = compare(before, after)["total"]
    assert duplicate["paired"] == 3 and duplicate["excluded"]["after"] == {"duplicate_evidence": 2}
    assert duplicate["excluded"]["before"] == {"duplicate_evidence": 1}
    for path, rows in ((before, a), (after, b)):
        write(path, [{**rows[0], "image": "sha256:" + "d" * 64}, *rows[1:]])
    mixed = compare(before, after)["total"]
    assert mixed["paired"] == 0 and mixed["excluded"]["before"] == {"mixed_runtimes": 4}


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for seed in (251217, 251218, 251219):
        _simulate(root, seed)
    invalid = root / "invalid.jsonl"
    for line in (b'{"a":1,"a":2}', b'[]', b'{' * (MAX_LINE + 1), b'\xff'):
        invalid.write_bytes(line)
        try:
            list(_read(invalid))
        except ValueError:
            continue
        raise AssertionError("accepted malformed or oversized input")
