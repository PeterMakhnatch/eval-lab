from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import _regrade_html, replay, replay_prepare, spec
from .rt_common import canon, sha256_text

MAX_ROWS, MAX_LINE, MAX_BYTES = 10_000, 64 << 10, 32 << 20
MAX_BATCH_RUNS = min(2048, MAX_ROWS)
SIDES = ("before", "after")
CELLS = ("00", "01", "10", "11")
DIGEST = re.compile(r"[0-9a-f]{64}")
ERROR_CODES = frozenset(("check_timeout", "timeout", "gates_exception", "verifier_exception", "verifier_error",
                         "snapshot_mismatch", "base_mismatch", "wal_chain_broken"))
Row = dict[str, Any]
Key = tuple[str, str]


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
                row = json.loads(line.decode("utf-8"), object_pairs_hook=replay_prepare.unique_fields)
                if not isinstance(row, dict):
                    raise ValueError("expected a JSON object")
            except (ValueError, RecursionError) as exc:
                raise ValueError(f"{path}:{n}: invalid receipt JSON: {exc}") from exc
            yield row


def _group(row: Row) -> Key:
    task, mode = row.get("task"), row.get("mode")
    return (task if isinstance(task, str) and spec.TASK_RE.fullmatch(task) else "?",
            mode if isinstance(mode, str) and mode in spec.MODES else "?")


def _orchestration(row: Row) -> str | None:
    return replay_prepare.orchestration(_group(row)[1], row.get("orchestration_mode"))


def _digest(value: Any) -> bool:
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def _coverage(rows: list[Row], side: str) -> Row:
    assert side in (*SIDES, "review") and len(rows) <= MAX_ROWS
    declarations = [row["batch"] for row in rows if "batch" in row]
    if not declarations:
        return {"status": "unknown" if rows else "empty", "received": len(rows), "expected": None}
    if len(declarations) != len(rows):
        raise ValueError(f"{side} mixes batch and standalone receipts")
    positions: set[int] = set()
    batch_id, expected = None, 0
    for item in declarations:
        if not isinstance(item, dict) or item.keys() != {"id", "size", "index"}:
            raise ValueError(f"invalid {side} batch declaration")
        key, size, index = item["id"], item["size"], item["index"]
        if (not _digest(key) or type(size) is not int or not 1 <= size <= MAX_BATCH_RUNS
                or type(index) is not int or not 1 <= index <= size):
            raise ValueError(f"invalid {side} batch ID, size or position")
        if batch_id is not None and (key, size) != (batch_id, expected):
            raise ValueError(f"mixed {side} batch IDs or sizes")
        if index in positions:
            raise ValueError(f"duplicate {side} batch position {index}")
        batch_id, expected = key, size
        positions.add(index)
    if len(positions) != expected:
        raise ValueError(f"incomplete {side} batch, received {len(positions)} of {expected} receipts")
    return {"status": "complete", "received": len(rows), "expected": expected}


def _key(row: Row) -> Key | None:
    files = row.get("files_sha256")
    if not isinstance(files, dict):
        return None
    events, bundle = files.get("events.jsonl"), files.get("repo.bundle")
    return (events, bundle) if _digest(events) and _digest(bundle) else None


def _grading_problem(row: Row, scored: float) -> str:
    expected = "equal_rewards" if row["status"] == "match" else "different_rewards"
    if row.get("reason") != expected:
        return "inconsistent_reason"
    return grade_problem(row, scored)


def grade_problem(row: Row, scored: float) -> str:
    if replay._reward_value(scored) is None:
        return "invalid_reward"
    failures, checks = row.get("failures"), row.get("checks")
    if not isinstance(failures, list) or len(failures) > 24 or not all(
        isinstance(f, str) and 0 < len(f) <= 100 and f.isprintable() and f.strip() == f for f in failures
    ):
        return "invalid_failures"
    if not isinstance(checks, dict) or len(checks) > 32 or not all(
        isinstance(k, str) and 0 < len(k) <= 64 and k.isprintable() and k.strip() == k and type(v) is bool for k, v in checks.items()
    ):
        return "invalid_checks"
    if any(row.get(k) is not None for k in ("error_type", "error")) or any(
        f.partition(":")[0] in ERROR_CODES for f in failures
    ):
        return "verifier_error"
    if any(f.startswith("check_failed:") and checks.get(f.partition(":")[2]) is not False for f in failures):
        return "inconsistent_checks"
    if (scored == 1 and not checks) or bool(scored) != (not failures and all(checks.values())):
        return "inconsistent_checks"
    return ""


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
    if row.get("orchestration_mode") is not None and _orchestration(row) is None:
        return "invalid_orchestration_mode"
    if why := _grading_problem(row, scored):
        return why
    if "historical_verifier_sha256" not in row or (
        row["historical_verifier_sha256"] is not None and not _digest(row["historical_verifier_sha256"])
    ):
        return "invalid_provenance"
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
    left, right = _orchestration(a), _orchestration(b)
    if left and right and left != right:
        return "orchestration_mode_changed"
    if a["image"] != b["image"] or a["runtime"] != b["runtime"]:
        return "runtime_changed"
    if a["files_sha256"]["reward.json"] != b["files_sha256"]["reward.json"]:
        return "recorded_reward_changed"
    if a["historical_verifier_sha256"] != b["historical_verifier_sha256"]:
        return "historical_verifier_changed"
    for key in ("stored_reward", "event_head", "base", "config_sha256", "summary_sha256"):
        if a[key] != b[key]:
            return key + "_changed"
    return ""


def _mixed_builds(pairs: list[tuple[Row, Row]]) -> dict[Key, str]:
    builds: dict[Key, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for pair in pairs:
        fields = builds[_group(pair[0])]
        for side, row in zip(SIDES, pair, strict=True):
            fields[f"mixed_{side}_verifiers"].add(row["current_verifier_sha256"])
            fields[f"mixed_{side}_task_definitions"].add(row["files_sha256"]["task.json"])
            fields[f"mixed_{side}_sources"].add(row["source_sha256"])
    return {key: next((why for why, digests in fields.items() if len(digests) > 1), "")
            for key, fields in builds.items()}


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


def compare(before: Path, after: Path, *, cases: list[Row] | None = None) -> Row:
    total, groups = Counts(), defaultdict(Counts)
    labels: dict[tuple[str, str, str], Counts] = defaultdict(Counts)
    index: dict[Key, dict[str, list[Row]]] = defaultdict(lambda: {s: [] for s in SIDES})

    def exclude(row: Row, side: str, why: str) -> None:
        assert why and side in SIDES
        total.excluded[side][why] += 1
        groups[_group(row)].excluded[side][why] += 1
        labels[*_group(row), _orchestration(row) or ""].excluded[side][why] += 1

    coverage = {}
    for side, path in zip(SIDES, (before, after), strict=True):
        entries = list(_read(path))
        coverage[side] = _coverage(entries, side)
        for line, row in enumerate(entries, 1):
            row["_line"] = line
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
    mixed = _mixed_builds(pairs)
    for a, b in pairs:
        why = "mixed_runtimes" if len(runtimes) > 1 else mixed[_group(a)]
        if why:
            exclude(a, "before", why)
            exclude(b, "after", why)
            continue
        cell = f"{int(a['replayed_reward'])}{int(b['replayed_reward'])}"
        assert cell in CELLS
        total.transitions[cell] += 1
        groups[_group(a)].transitions[cell] += 1
        label = _orchestration(a) if a.get("orchestration_mode") == b.get("orchestration_mode") else None
        labels[*_group(a), label or ""].transitions[cell] += 1
        if cases is not None:
            cases.append(_regrade_html.case(a, b, cell, label))
    results: list[Row] = [{"task": task, "mode": mode, **groups[task, mode].report()} for task, mode in sorted(groups)]
    breakdown: list[Row] = [{"task": task, "mode": mode, "orchestration_mode": label or None, **count.report()}
                            for (task, mode, label), count in sorted(labels.items())]
    counts = total.report()
    for rows in (results, breakdown):
        assert all(sum(row[k] for row in rows) == counts[k] for k in (*SIDES, "paired"))
    return {"schema": 1, "total": counts, "coverage": coverage,
            "by_task_mode": results, "by_task_orchestration": breakdown}


def _text(report: Row) -> str:
    lines = [_regrade_html.coverage_text(report), "Scores read before then after. 01 means a change from 0 to 1.",
             "before after paired    00    01    10    11  task / base mode / orchestration"]
    for row in [report["total"], *report["by_task_orchestration"]]:
        label = f"{row['task']} / {row['mode']} / {row['orchestration_mode'] or 'unknown'}" if "task" in row else "total"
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
        epilog="Each input must contain one complete batch or standalone receipts with unknown coverage. "
               "Empty inputs return 2 without writing HTML. Batch positions are never pairing keys. "
               "Pairs require the same event file, bundle, task, mode, recorded evidence and runtime. "
               "Orchestration comes from the run summary. Conflicts are excluded. A missing label on either side stays unknown. "
               "Each side must use one verifier, task definition and source build per task and base mode. "
               "These may change between sides. Historical verifier hashes must agree, including unknown values. "
               "Counts exclude mixed builds, duplicates, invalid scores, grading errors and unmeasured receipts. "
               "01 means before 0 and after 1. Exit 0 with pairs, 2 with none or invalid input. "
               "Limits per file are 10,000 receipts, 64 KiB per line and 32 MiB total.",
    )
    parser.add_argument("before", type=Path, metavar="BEFORE.jsonl", help="receipts from the earlier verifier")
    parser.add_argument("after", type=Path, metavar="AFTER.jsonl", help="receipts from the later verifier")
    parser.add_argument("--json", action="store_true",
                        help="print totals, task, base mode and orchestration counts, and exclusions as JSON")
    parser.add_argument("--html", type=Path, metavar="NEW.html",
                        help="also save an offline case browser with check names, row numbers and hashes (new path, 32 MiB max)")
    args = parser.parse_args(argv)
    cases: list[Row] = []
    report = compare(args.before, args.after, cases=cases if args.html else None)
    if args.html:
        if any(info["status"] == "empty" for info in report["coverage"].values()):
            print("No HTML written. An empty input may indicate interruption before the first receipt.", file=sys.stderr)
        else:
            _regrade_html.write(args.html, report, cases)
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
        "current_verifier_sha256": digest, "source_sha256": digest, "historical_verifier_sha256": None,
        "reason": "equal_rewards" if score else "different_rewards",
        "checks": {"unit": bool(score)}, "failures": [] if score else ["check_failed:unit"],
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
        ({"reason": "equal_rewards"}, "inconsistent_reason"),
        ({"reason": "verifier_error"}, "inconsistent_reason"),
        ({"reason": None}, "inconsistent_reason"),
        ({"error_type": "TimeoutExpired"}, "verifier_error"),
        ({"error": "verifier crashed"}, "verifier_error"),
        ({"failures": ["check_timeout:unit"]}, "verifier_error"),
        ({"failures": ["check_timeout"]}, "verifier_error"),
        ({"failures": ["gates_exception"]}, "verifier_error"),
        ({"failures": ["verifier_exception"]}, "verifier_error"),
        ({"failures": ["snapshot_mismatch"]}, "verifier_error"),
        ({"failures": ["base_mismatch"]}, "verifier_error"),
        ({"failures": "check_failed:unit"}, "invalid_failures"),
        ({"failures": [None]}, "invalid_failures"),
        ({"checks": {"unit": 0}}, "invalid_checks"),
        ({"checks": [], "failures": []}, "invalid_checks"),
        ({"checks": {"unit": True}}, "inconsistent_checks"),
        ({"checks": {"unit": True}, "failures": []}, "inconsistent_checks"),
        ({"checks": {}, "failures": []}, "inconsistent_checks"),
        ({"historical_verifier_sha256": "bad"}, "invalid_provenance"),
        ({"historical_verifier_sha256": "e" * 64}, "historical_verifier_changed"),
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


def _simulate_builds(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    paths = (root / "a.jsonl", root / "b.jsonl")
    arms = [[_receipt(i, j, f"{side}-{i % 2}-{i // 4}") for i in range(6)] for j, side in enumerate(SIDES)]
    for arm in arms:
        arm[0]["orchestration_mode"], arm[2]["orchestration_mode"] = "team", "team-falsify"
        arm[0]["historical_verifier_sha256"] = "e" * 64
        for row in arm[4:]:
            row["task"] = "another-task"

    def count(side: int, change: Row) -> Row:
        for i, (path, rows) in enumerate(zip(paths, arms, strict=True)):
            batch = [{**rows[0], **change}, *rows[1:]] if i == side else rows
            path.write_text("".join(canon(row) + "\n" for row in rng.sample(batch, len(batch))), encoding="utf-8")
        return compare(*paths)["total"]

    assert count(0, {})["transitions"]["01"] == 6
    for i, side in enumerate(SIDES):
        files = arms[i][0]["files_sha256"]
        for change, category in (
            ({"current_verifier_sha256": "a" * 64}, "verifiers"),
            ({"files_sha256": {**files, "task.json": "b" * 64}}, "task_definitions"),
            ({"source_sha256": "c" * 64}, "sources"),
        ):
            result = count(i, change)
            assert result["paired"] == result["transitions"]["01"] == 4, (seed, side, category)
            why = f"mixed_{side}_{category}"
            assert result["excluded"] == {s: {why: 2} for s in SIDES}, (seed, change, result)
    for change, why in (
        ({"reason": "different_rewards"}, "inconsistent_reason"),
        ({"failures": ["check_failed:unit"]}, "inconsistent_checks"),
        ({"checks": {"unit": False}}, "inconsistent_checks"),
        ({"checks": {}}, "inconsistent_checks"),
        ({"historical_verifier_sha256": "a" * 64}, "historical_verifier_changed"),
    ):
        result = count(1, change)
        assert result["paired"] == 5 and result["excluded"]["after"] == {why: 1}, (seed, change, result)


def _simulate_orchestration(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    a, b = root / "labels-before", root / "labels-after"
    labels = [(base, value) for base, values in replay_prepare.ORCHESTRATIONS.items() for value in values]
    rng.shuffle(labels)
    before = [{**_receipt(i, 0, "old"), "mode": mode, "orchestration_mode": label}
              for i, (mode, label) in enumerate(labels)]
    after = [{**_receipt(i, 1, "new"), "mode": mode, "orchestration_mode": label}
             for i, (mode, label) in enumerate(labels)]

    def write(path: Path, rows: list[Row]) -> None:
        path.write_text("".join(canon(row) + "\n" for row in rng.sample(rows, len(rows))), encoding="utf-8")

    write(a, before)
    write(b, after)
    valid = compare(a, b)
    assert len(valid["by_task_mode"]) == 3 and valid["total"]["paired"] == len(labels)
    assert {row["orchestration_mode"] for row in valid["by_task_orchestration"]} == {label for _, label in labels}
    index = labels.index(("solo", "review-loop"))
    for label in (False, [], "", "team", "private-method", "mini-swarm"):
        after[index]["orchestration_mode"] = label
        write(b, after)
        report = compare(a, b)
        reason = "orchestration_mode_changed" if label == "mini-swarm" else "invalid_orchestration_mode"
        assert report["total"]["excluded"]["after"] == {reason: 1} and "private-method" not in canon(report)
        assert report["total"]["paired"] == len(labels) - 1
    del after[index]["orchestration_mode"]
    write(b, after)
    for path, other, cell in ((a, b, "01"), (b, a, "10"), (b, b, "11")):
        cases: list[Row] = []
        old = compare(path, other, cases=cases)
        assert old["total"]["transitions"][cell] == len(labels)
        if path == a:
            assert old["by_task_mode"] == valid["by_task_mode"]
        assert sum(row["orchestration_mode"] is None for row in cases) == 1
        assert "solo / unknown" in _text(old) and "mini-swarm-falsify" in _text(old)


def _simulate_html(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    work = root / f"browser-{seed}"
    work.mkdir()
    a, b = work / "before", work / "after"
    secret = "omit-this-trial-name"
    check = "</script><img src=x>"
    before = [{**_receipt(i, i // 2, "old"), "trial": secret} for i in range(4)]
    after = [_receipt(i, i % 2, "new") for i in range(4)]
    before[1]["orchestration_mode"] = after[1]["orchestration_mode"] = "review-loop"
    before[2]["orchestration_mode"] = None
    before[2]["checks"] = {check: True}
    after[3]["reason"] = "verifier_error"
    for path, entries in ((a, before), (b, after)):
        rng.shuffle(entries)
        path.write_text("".join(canon(v) + "\n" for v in entries), encoding="utf-8")
    cases: list[Row] = []
    result = compare(a, b, cases=cases)
    assert result == compare(a, b) and result["total"]["paired"] == len(cases) == 3
    assert {item["transition"] for item in cases} == {"00", "01", "10"}
    assert result["total"]["excluded"]["after"] == {"inconsistent_reason": 1}
    for item in cases:
        for side, rows in (("before", before), ("after", after)):
            source = rows[item[side]["line"] - 1]
            assert source["files_sha256"]["repo.bundle"] == item["bundle"]
            assert source["checks"] == item[side]["checks"]
    dest = work / "view.html"
    _regrade_html.write(dest, result, cases)
    content = dest.read_text(encoding="utf-8")
    assert secret not in content and check not in content and content.count("</script>") == 2
    assert "sha256-" in content and "unsafe-inline" not in content
    saved = content.split('id="receipts">', 1)[1].split("</script>", 1)[0]
    assert json.loads(saved) == {"cases": cases, "total": result["total"]}
    assert {row["orchestration_mode"] for row in cases} == {None, "review-loop"}
    assert 'id="orchestration_mode"' in content
    for path in (a, b, dest):
        original = path.read_bytes()
        try:
            _regrade_html.write(path, result, cases)
        except FileExistsError:
            assert path.read_bytes() == original
            continue
        raise AssertionError("overwrote existing report or evidence")
    assert len(list(work.iterdir())) == 3


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for seed in (251217, 251218, 251219):
        _simulate(root, seed)
        _simulate_builds(root, seed)
        _simulate_orchestration(root, seed)
        _simulate_html(root, seed)
    invalid = root / "invalid.jsonl"
    for line in (b'{"a":1,"a":2}', b'[]', b'{' * (MAX_LINE + 1), b'\xff'):
        invalid.write_bytes(line)
        try:
            list(_read(invalid))
        except ValueError:
            continue
        raise AssertionError("accepted malformed or oversized input")
