from __future__ import annotations

import argparse
import json
import math
import random
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA, MAX_RUNS, MAX_REVISIONS, MAX_SUITES = 1, 8_192, 1_024, 128
MAX_STEPS, MAX_REPEATS, MAX_ORDER = 64, 1_024, 1_000_000
MAX_REVISION_BYTES = 1 << 20
DEFAULT_MIN_REPEATS, DEFAULT_MIN_AGREEMENT = 1, 0.5
DEFAULT_MIN_CONFIDENCE, DEFAULT_MAX_STEPS, PASS_REWARD = 0.5, 16, 1.0
_REASONS = frozenset(("no_flip", "flip", "no_conclusive", "non_monotonic", "step_bound", "boundary_gap", "low_confidence"))
_KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")
_REV = re.compile(r"[A-Za-z0-9._:-]{1,64}\Z")
_SQL = "SELECT run_key, task, mode, reward FROM runs ORDER BY run_key LIMIT ?"
Case = tuple[str, str, str, int, float | None]


class _Rev:
    def __init__(self, revision: str, order: int, passed: int, total: int) -> None:
        assert _REV.fullmatch(revision) is not None and type(order) is int
        assert 0 <= passed <= total and 0 < total <= MAX_REPEATS
        failed = total - passed
        self.revision, self.order = revision, order
        self.passed, self.total, self.failed = passed, total, failed
        self.verdict = "pass" if passed > failed else "fail" if failed > passed else "tie"
        self.agreement = max(passed, failed) / total
        self.conclusive = False


def _bounded_int(raw: str, upper: int, label: str) -> int:
    try:
        value = int(raw)
        assert 1 <= value <= upper
    except (ValueError, AssertionError) as exc:
        raise argparse.ArgumentTypeError(f"{label} must be an integer from 1 to {upper}") from exc
    return value


def _unit_interval(raw: str) -> float:
    try:
        value = float(raw)
        assert math.isfinite(value) and 0.0 <= value <= 1.0
    except (ValueError, AssertionError) as exc:
        raise argparse.ArgumentTypeError("must be a finite number from 0 to 1") from exc
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites.run_bisect", description="Bisect stored runs by harness revision to the first suite verdict flip.")
    parser.add_argument("--db", required=True, type=Path, help="read-only repo-suites SQLite store")
    parser.add_argument("--revisions", required=True, type=Path, help="JSON map of run key to revision and order")
    parser.add_argument("--task")
    parser.add_argument("--mode")
    parser.add_argument("--min-repeats", type=lambda raw: _bounded_int(raw, MAX_REPEATS, "--min-repeats"), default=DEFAULT_MIN_REPEATS)
    parser.add_argument("--min-agreement", type=_unit_interval, default=DEFAULT_MIN_AGREEMENT)
    parser.add_argument("--min-confidence", type=_unit_interval, default=DEFAULT_MIN_CONFIDENCE)
    parser.add_argument("--max-steps", type=lambda raw: _bounded_int(raw, MAX_STEPS, "--max-steps"), default=DEFAULT_MAX_STEPS)
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every suite has no flip")
    parser.add_argument("--out", type=Path, help="write the report to this path instead of stdout")
    return parser


def _plain_file(path: Path, label: str) -> None:
    if not isinstance(path, Path) or path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} not found: {path}")


def _entry(key: Any, entry: Any) -> tuple[str, int]:
    if not isinstance(key, str) or _KEY.fullmatch(key) is None:
        raise ValueError("run key must match [A-Za-z0-9._:-]{1,128}")
    if not isinstance(entry, dict) or set(entry) != {"revision", "order"}:
        raise ValueError(f"revision entry for {key} must contain revision and order")
    revision, order = entry["revision"], entry["order"]
    if not isinstance(revision, str) or _REV.fullmatch(revision) is None:
        raise ValueError(f"invalid harness revision for {key}")
    if type(order) is not int or not 0 <= order <= MAX_ORDER:
        raise ValueError(f"invalid revision order for {key}")
    return revision, order


def _load_revisions(path: Path) -> dict[str, tuple[str, int]]:
    _plain_file(path, "revisions file")
    if path.stat().st_size > MAX_REVISION_BYTES:
        raise ValueError(f"revisions file exceeds {MAX_REVISION_BYTES} bytes")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid revisions JSON: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"runs"} or not isinstance(data["runs"], dict):
        raise ValueError("revisions file must be an object with a runs object")
    runs = data["runs"]
    if len(runs) > MAX_RUNS:
        raise ValueError(f"revisions file exceeds {MAX_RUNS} runs")
    mapping: dict[str, tuple[str, int]] = {}
    orders: dict[str, int] = {}
    seen: dict[int, str] = {}
    for index, (key, entry) in enumerate(runs.items()):
        assert index < MAX_RUNS
        revision, order = _entry(key, entry)
        prior, owner = orders.get(revision), seen.get(order)
        if prior is not None and prior != order:
            raise ValueError(f"revision {revision} has conflicting orders")
        if owner is not None and owner != revision:
            raise ValueError(f"order {order} is used by {owner} and {revision}")
        orders[revision], seen[order], mapping[key] = order, revision, (revision, order)
        if len(orders) > MAX_REVISIONS:
            raise ValueError(f"revisions exceed {MAX_REVISIONS}")
    return mapping


def _reward(key: str, task: Any, mode: Any, reward: Any) -> tuple[str, str, float | None]:
    bad = reward is not None and (
        isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(float(reward))
    )
    if bad:
        raise ValueError(f"non-finite reward for run {key}")
    return task if isinstance(task, str) else "", mode if isinstance(mode, str) else "", None if reward is None else float(reward)


def _load_runs(db_path: Path) -> dict[str, tuple[str, str, float | None]]:
    _plain_file(db_path, "store")
    with closing(store._readonly(db_path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(_SQL, (MAX_RUNS + 1,)).fetchall()
    if len(rows) > MAX_RUNS:
        raise ValueError(f"store exceeds {MAX_RUNS} runs")
    stored: dict[str, tuple[str, str, float | None]] = {}
    for index, (key, task, mode, reward) in enumerate(rows):
        assert index < MAX_RUNS and isinstance(key, str) and key not in stored
        stored[key] = _reward(key, task, mode, reward)
    return stored


def _chosen(
    stored: Mapping[str, tuple[str, str, float | None]], mapping: Mapping[str, tuple[str, int]],
    task: str | None, mode: str | None,
) -> list[tuple[str, str, str, str, int, float]]:
    for index, key in enumerate(mapping):
        assert index < MAX_RUNS
        if key not in stored:
            raise ValueError(f"revisions entry has no stored run: {key}")
    chosen: list[tuple[str, str, str, str, int, float]] = []
    for index, (key, (task_name, mode_name, reward)) in enumerate(stored.items()):
        assert index < MAX_RUNS
        skipped = reward is None or (task is not None and task_name != task) or (mode is not None and mode_name != mode)
        if skipped:
            continue
        if key not in mapping:
            raise ValueError(f"stored run has no harness revision: {key}")
        if not task_name or not mode_name:
            raise ValueError(f"run {key} is missing task or mode")
        revision, order = mapping[key]
        chosen.append((key, task_name, mode_name, revision, order, reward))
    assert len(chosen) <= MAX_RUNS
    return chosen


def _group(chosen: Sequence[tuple[str, str, str, str, int, float]]) -> list[tuple[tuple[str, str], list[_Rev]]]:
    buckets: dict[tuple[str, str, str], list[int]] = {}
    orders: dict[tuple[str, str, str], int] = {}
    for index, (_key, task, mode, revision, order, reward) in enumerate(chosen):
        assert index < MAX_RUNS
        ident = (task, mode, revision)
        bucket = buckets.setdefault(ident, [0, 0])
        orders.setdefault(ident, order)
        assert orders[ident] == order
        bucket[1] += 1
        bucket[0] += int(reward == PASS_REWARD)
        if bucket[1] > MAX_REPEATS:
            raise ValueError(f"revision {revision} exceeds {MAX_REPEATS} repeats")
    by_suite: dict[tuple[str, str], list[_Rev]] = {}
    for (task, mode, revision), (passed, total) in buckets.items():
        by_suite.setdefault((task, mode), []).append(_Rev(revision, orders[(task, mode, revision)], passed, total))
    if len(by_suite) > MAX_SUITES:
        raise ValueError(f"bisect exceeds {MAX_SUITES} suites")
    grouped: list[tuple[tuple[str, str], list[_Rev]]] = []
    for key in sorted(by_suite):
        rows = sorted(by_suite[key], key=lambda rev: (rev.order, rev.revision))
        if len(rows) > MAX_REVISIONS:
            raise ValueError(f"suite {key[0]}/{key[1]} exceeds {MAX_REVISIONS} revisions")
        grouped.append((key, rows))
    assert len(grouped) <= MAX_SUITES
    return grouped


def _scan(verdicts: Sequence[str]) -> tuple[bool, int]:
    assert 0 < len(verdicts) <= MAX_REVISIONS
    baseline, flip_at, monotone, seen = verdicts[0], -1, True, False
    for index, verdict in enumerate(verdicts):
        assert index < MAX_REVISIONS
        if verdict == baseline:
            monotone = monotone and not seen
            continue
        if flip_at < 0:
            flip_at, seen = index, True
            continue
        if verdict != verdicts[flip_at]:
            monotone = False
    if not monotone:
        assert flip_at > 0
    return monotone, flip_at


def _bisect_indexes(verdicts: Sequence[str], max_steps: int) -> tuple[int, list[int], int, int, bool]:
    count = len(verdicts)
    assert 0 < count <= MAX_REVISIONS and 1 <= max_steps <= MAX_STEPS
    probes = [0]
    if count == 1 or len(probes) >= max_steps:
        return len(probes), probes, 0, count - 1, count == 1
    probes.append(count - 1)
    lo, hi = 0, count - 1
    if verdicts[hi] == verdicts[lo]:
        return len(probes), probes, lo, hi, True
    while hi - lo > 1 and len(probes) < max_steps:
        mid = (lo + hi) // 2
        assert lo < mid < hi and len(probes) < MAX_STEPS
        probes.append(mid)
        if verdicts[mid] == verdicts[0]:
            lo = mid
        else:
            hi = mid
    assert len(probes) <= max_steps
    return len(probes), probes, lo, hi, hi - lo == 1


def _flip_body(conclusive: Sequence[_Rev], index: int) -> dict[str, Any]:
    assert 0 < index < len(conclusive) <= MAX_REVISIONS
    current, previous = conclusive[index], conclusive[index - 1]
    assert current.verdict != previous.verdict and current.verdict in ("pass", "fail")
    current_agreement, previous_agreement = round(current.agreement, 6), round(previous.agreement, 6)
    current_ci, previous_ci = store._reliability_row(current.passed, current.total), store._reliability_row(previous.passed, previous.total)
    current_interval = float(current_ci["ci_low"]) if current.verdict == "pass" else round(1.0 - float(current_ci["ci_high"]), 4)
    previous_interval = float(previous_ci["ci_low"]) if previous.verdict == "pass" else round(1.0 - float(previous_ci["ci_high"]), 4)
    return {
        "revision": current.revision, "order": current.order, "previous": previous.revision,
        "previous_order": previous.order, "direction": f"{previous.verdict}_to_{current.verdict}",
        "confidence": round(min(current_agreement, previous_agreement), 6),
        "interval_confidence": round(min(current_interval, previous_interval), 4),
        "repeats": current.total, "passed": current.passed, "failed": current.failed,
        "agreement": current_agreement, "previous_repeats": previous.total,
        "previous_passed": previous.passed, "previous_agreement": previous_agreement,
        "ci_low": current_ci["ci_low"], "ci_high": current_ci["ci_high"],
        "previous_ci_low": previous_ci["ci_low"], "previous_ci_high": previous_ci["ci_high"],
    }


def _gap(revs: Sequence[_Rev], low_order: int, high_order: int) -> bool:
    assert low_order < high_order and len(revs) <= MAX_REVISIONS
    for index, rev in enumerate(revs):
        assert index < MAX_REVISIONS
        if not rev.conclusive and low_order < rev.order < high_order:
            return True
    return False


def _search(revs: Sequence[_Rev], max_steps: int, min_confidence: float) -> dict[str, Any]:
    conclusive = [rev for rev in revs if rev.conclusive]
    assert len(conclusive) <= MAX_REVISIONS
    if not conclusive:
        return {"ok": False, "reason": "no_conclusive", "method": "none", "monotonic": True, "steps": 0, "probes": [], "flip": None, "bracket": None}
    verdicts = [rev.verdict for rev in conclusive]
    monotone, flip_at = _scan(verdicts)
    steps, indexes, lo, hi, closed = _bisect_indexes(verdicts, max_steps)
    probes = [conclusive[index].revision for index in indexes]
    bracket = None
    if not closed:
        low, high = conclusive[lo], conclusive[hi]
        bracket = {"low_revision": low.revision, "low_order": low.order, "high_revision": high.revision, "high_order": high.order}
    reason, method, flip = "no_flip", "bisect", None
    if not monotone:
        reason, method, flip = "non_monotonic", "scan", _flip_body(conclusive, flip_at)
    elif not closed:
        reason = "step_bound"
    elif verdicts[hi] != verdicts[0]:
        assert hi == lo + 1 and flip_at == hi
        flip = _flip_body(conclusive, hi)
        if _gap(revs, conclusive[lo].order, conclusive[hi].order):
            reason = "boundary_gap"
        elif flip["confidence"] < min_confidence:
            reason = "low_confidence"
        else:
            reason = "flip"
    else:
        assert flip_at < 0
    assert reason in _REASONS and steps == len(probes) <= MAX_STEPS
    return {"ok": reason == "no_flip", "reason": reason, "method": method, "monotonic": monotone, "steps": steps, "probes": probes, "flip": flip, "bracket": bracket}


def _suite_report(
    task: str, mode: str, revs: list[_Rev], min_repeats: int, min_agreement: float,
    min_confidence: float, max_steps: int,
) -> dict[str, Any]:
    assert 0 < len(revs) <= MAX_REVISIONS
    for index, rev in enumerate(revs):
        assert index < MAX_REVISIONS
        rev.conclusive = rev.total >= min_repeats and rev.verdict != "tie" and rev.agreement >= min_agreement
    search = _search(revs, max_steps, min_confidence)
    rows = []
    for index, rev in enumerate(revs):
        assert index < MAX_REVISIONS
        ci = store._reliability_row(rev.passed, rev.total)
        rows.append({
            "revision": rev.revision, "order": rev.order, "repeats": rev.total, "passed": rev.passed,
            "failed": rev.failed, "verdict": rev.verdict, "agreement": round(rev.agreement, 6),
            "conclusive": rev.conclusive, "ci_low": ci["ci_low"], "ci_high": ci["ci_high"],
        })
    run_count = sum(rev.total for rev in revs)
    assert 0 < run_count <= MAX_RUNS and search["ok"] is (search["reason"] == "no_flip")
    return {"task": task, "mode": mode, "run_count": run_count, "revision_count": len(revs),
            "conclusive_count": sum(rev.conclusive for rev in revs), "revisions": rows, **search}


def _limits(
    task: str | None, mode: str | None, min_repeats: int, min_agreement: float,
    min_confidence: float, max_steps: int,
) -> None:
    for name, value in (("task", task), ("mode", mode)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} filter must be a non-empty string")
    if type(min_repeats) is not int or not 1 <= min_repeats <= MAX_REPEATS:
        raise ValueError(f"min_repeats must be an integer from 1 to {MAX_REPEATS}")
    if type(max_steps) is not int or not 1 <= max_steps <= MAX_STEPS:
        raise ValueError(f"max_steps must be an integer from 1 to {MAX_STEPS}")
    for name, value in (("min_agreement", min_agreement), ("min_confidence", min_confidence)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError(f"{name} must be a finite number from 0 to 1")
        if not 0.0 <= float(value) <= 1.0:
            raise ValueError(f"{name} must be a finite number from 0 to 1")


def bisect_runs(
    db_path: Path, revisions_path: Path, task: str | None = None, mode: str | None = None,
    min_repeats: int = DEFAULT_MIN_REPEATS, min_agreement: float = DEFAULT_MIN_AGREEMENT,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE, max_steps: int = DEFAULT_MAX_STEPS,
) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(revisions_path, Path)
    _limits(task, mode, min_repeats, min_agreement, min_confidence, max_steps)
    stored, mapping = _load_runs(db_path), _load_revisions(revisions_path)
    grouped = _group(_chosen(stored, mapping, task, mode))
    agreement, confidence = round(float(min_agreement), 6), round(float(min_confidence), 6)
    suites = [_suite_report(key[0], key[1], rows, min_repeats, agreement, confidence, max_steps) for key, rows in grouped]
    assert len(suites) <= MAX_SUITES
    return {
        "schema": SCHEMA, "ok": all(item["ok"] for item in suites), "task_filter": task, "mode_filter": mode,
        "min_repeats": min_repeats, "min_agreement": agreement, "min_confidence": confidence,
        "max_steps": max_steps, "run_count": sum(item["run_count"] for item in suites),
        "suite_count": len(suites), "flip_count": sum(item["flip"] is not None for item in suites), "suites": suites,
    }


def format_text(report: Mapping[str, Any]) -> str:
    lines = [f"schema={report['schema']} ok={str(report['ok']).lower()} suites={report['suite_count']} flips={report['flip_count']} runs={report['run_count']}"]
    for index, suite in enumerate(report["suites"]):
        assert index < MAX_SUITES
        flip, bracket = suite["flip"], suite["bracket"]
        target = "none" if flip is None else str(flip["revision"])
        direction = "none" if flip is None else str(flip["direction"])
        confidence = "none" if flip is None else f"{flip['confidence']:.6f}"
        span = "none" if bracket is None else f"{bracket['low_revision']}..{bracket['high_revision']}"
        probes = ",".join(suite["probes"]) or "none"
        lines.append(f"task={suite['task']} mode={suite['mode']} ok={str(suite['ok']).lower()} reason={suite['reason']} method={suite['method']} monotonic={str(suite['monotonic']).lower()} steps={suite['steps']} runs={suite['run_count']} revisions={suite['revision_count']} conclusive={suite['conclusive_count']} probes={probes} flip={target} direction={direction} confidence={confidence} bracket={span}")
        for row_index, row in enumerate(suite["revisions"]):
            assert row_index < MAX_REVISIONS
            flag = "yes" if row["conclusive"] else "no"
            lines.append(f"  revision={row['revision']} order={row['order']} verdict={row['verdict']} repeats={row['repeats']} passed={row['passed']} failed={row['failed']} agreement={row['agreement']:.6f} conclusive={flag}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
        return int(args.strict and not report["ok"])
    if args.out.is_symlink():
        raise ValueError("--out must not be a symlink")
    for victim in (args.db, args.revisions):
        same = args.out.resolve() == victim.resolve() or (args.out.exists() and victim.exists() and args.out.samefile(victim))
        if same:
            raise ValueError("--out must not overwrite an input")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = bisect_runs(
            args.db, args.revisions, args.task, args.mode, args.min_repeats,
            args.min_agreement, args.min_confidence, args.max_steps,
        )
        return _emit(args, report)
    except (OSError, UnicodeError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code: int | str | None = main(argv)
        except SystemExit as exc:
            code = exc.code
    if code is None:
        code = 0
    assert isinstance(code, int)
    return code, output.getvalue(), errors.getvalue()


def _write_store(db: Path, revisions: Path, cases: Sequence[Case], seed: int) -> None:
    assert len(cases) <= MAX_RUNS
    rows: list[tuple[str, str, str, float | None]] = []
    mapping: dict[str, tuple[str, int]] = {}
    for index, (task, mode, revision, order, reward) in enumerate(cases):
        assert index < MAX_RUNS
        key = f"k{index:04d}"
        rows.append((key, task, mode, reward))
        mapping[key] = (revision, order)
    rng = random.Random(seed)
    rng.shuffle(rows)
    keys = list(mapping)
    rng.shuffle(keys)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", rows)
    payload = {"runs": {key: {"revision": mapping[key][0], "order": mapping[key][1]} for key in keys}}
    revisions.write_text(json.dumps(payload), encoding="utf-8")


def _happy_cases() -> list[Case]:
    cases: list[Case] = []
    for order in range(8):
        if order < 4:
            rewards: tuple[float, ...] = (1.0, 1.0)
        elif order == 4:
            rewards = (1.0, 1.0, 1.0)
        elif order == 5:
            rewards = (0.0, 0.0, 1.0)
        else:
            rewards = (0.0, 0.0)
        for reward in rewards:
            cases.append(("api", "team", f"r{order}", order, reward))
    for order in range(4):
        cases.append(("queue", "solo", f"r{order}", order, 1.0))
        cases.append(("queue", "solo", f"r{order}", order, 1.0))
    cases.append(("api", "team", "r0", 0, None))
    assert len(cases) <= MAX_RUNS
    return cases


def _pairs(rewards: Sequence[tuple[str, int, float]]) -> list[Case]:
    return [("api", "team", revision, order, reward) for revision, order, reward in rewards for _ in range(2)]


def _expect_happy(report: Mapping[str, Any]) -> None:
    assert report["ok"] is False and report["suite_count"] == 2 and report["flip_count"] == 1 and report["run_count"] == 26
    suites = {item["task"]: item for item in report["suites"]}
    api, queue = suites["api"], suites["queue"]
    flip = api["flip"]
    assert api["reason"] == "flip" and api["method"] == "bisect" and api["probes"] == ["r0", "r7", "r3", "r5", "r4"]
    assert flip["revision"] == "r5" and flip["previous"] == "r4" and flip["direction"] == "pass_to_fail" and flip["confidence"] == 0.666667 and flip["repeats"] == 3 and flip["passed"] == 1 and flip["failed"] == 2
    current, previous = store._reliability_row(1, 3), store._reliability_row(3, 3)
    interval = round(min(previous["ci_low"], round(1.0 - current["ci_high"], 4)), 4)
    assert flip["ci_low"] == current["ci_low"] and flip["interval_confidence"] == interval
    assert queue["ok"] is True and queue["reason"] == "no_flip" and queue["probes"] == ["r0", "r3"]


def _raises(fragment: str, call: Callable[[], object]) -> None:
    try:
        call()
    except ValueError as exc:
        assert fragment in str(exc)
        return
    raise AssertionError(fragment)


def _dst_shapes(root: Path) -> None:
    up_db, up_map = root / "up.db", root / "up.json"
    _write_store(up_db, up_map, _pairs((("r0", 0, 0.0), ("r1", 1, 0.0), ("r2", 2, 1.0), ("r3", 3, 1.0))), 1)
    up = bisect_runs(up_db, up_map)["suites"][0]
    assert up["reason"] == "flip" and up["flip"]["direction"] == "fail_to_pass" and up["flip"]["revision"] == "r2"
    assert up["probes"] == ["r0", "r3", "r1", "r2"]
    wavy_db, wavy_map = root / "wavy.db", root / "wavy.json"
    _write_store(wavy_db, wavy_map, _pairs((("r0", 0, 1.0), ("r1", 1, 0.0), ("r2", 2, 1.0))), 2)
    wave = bisect_runs(wavy_db, wavy_map)["suites"][0]
    assert wave["reason"] == "non_monotonic" and wave["method"] == "scan" and wave["flip"]["revision"] == "r1"
    gap_db, gap_map = root / "gap.db", root / "gap.json"
    gap_cases = _pairs((("r0", 0, 1.0), ("r2", 2, 0.0)))
    gap_cases.extend((("api", "team", "r1", 1, 1.0), ("api", "team", "r1", 1, 0.0)))
    _write_store(gap_db, gap_map, gap_cases, 3)
    gap = bisect_runs(gap_db, gap_map)["suites"][0]
    assert gap["reason"] == "boundary_gap" and gap["flip"]["revision"] == "r2" and gap["revisions"][1]["conclusive"] is False
    empty_db, empty_map = root / "empty.db", root / "empty.json"
    with closing(sqlite3.connect(empty_db)) as conn, conn:
        store._init_db(conn)
    empty_map.write_text(canon({"runs": {}}), encoding="utf-8")
    empty = bisect_runs(empty_db, empty_map)
    assert empty["ok"] is True and empty["suite_count"] == 0 and empty["run_count"] == 0


def _dst_faults(root: Path, db: Path, revisions: Path) -> None:
    bare = root / "bare.db"
    with closing(sqlite3.connect(bare)) as conn, conn:
        store._init_db(conn)
        conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES ('k0000','api','team',1)")
    (root / "bare.json").write_text(canon({"runs": {}}), encoding="utf-8")
    _raises("no harness revision", lambda: bisect_runs(bare, root / "bare.json"))
    stale = root / "stale.json"
    stale.write_text(json.dumps({"runs": {"absent": {"revision": "r0", "order": 0}}}), encoding="utf-8")
    _raises("no stored run", lambda: bisect_runs(db, stale))
    conflict = {"runs": {"k0000": {"revision": "r0", "order": 0}, "k0001": {"revision": "r0", "order": 1}}}
    (root / "conflict.json").write_text(json.dumps(conflict), encoding="utf-8")
    _raises("conflicting orders", lambda: bisect_runs(db, root / "conflict.json"))
    shared = {"runs": {"k0000": {"revision": "r0", "order": 0}, "k0001": {"revision": "r1", "order": 0}}}
    (root / "shared.json").write_text(json.dumps(shared), encoding="utf-8")
    _raises("used by", lambda: bisect_runs(db, root / "shared.json"))
    (root / "bool.json").write_text(json.dumps({"runs": {"k0000": {"revision": "r0", "order": True}}}), encoding="utf-8")
    _raises("invalid revision order", lambda: bisect_runs(db, root / "bool.json"))
    (root / "huge.json").write_bytes(b"{" + b" " * MAX_REVISION_BYTES)
    _raises("exceeds", lambda: bisect_runs(db, root / "huge.json"))
    link = root / "link.json"
    link.symlink_to(revisions)
    _raises("not found", lambda: bisect_runs(db, link))
    _raises("filter", lambda: bisect_runs(db, revisions, task=" "))
    _raises("min_repeats", lambda: bisect_runs(db, revisions, min_repeats=0))
    _raises("max_steps", lambda: bisect_runs(db, revisions, max_steps=MAX_STEPS + 1))
    _raises("min_confidence", lambda: bisect_runs(db, revisions, min_confidence=1.5))


def _dst_cli(db: Path, revisions: Path) -> None:
    code, out, err = _capture(["--help"])
    assert code == 0 and err == "" and "--json" in out and "--strict" in out and "--out" in out
    args = build_parser().parse_args(["--db", "db", "--revisions", "rev"])
    assert not args.strict and not args.json and args.out is None and args.min_repeats == 1 and args.max_steps == 16
    prefix = ["--db", str(db), "--revisions", str(revisions)]
    code, out, err = _capture(prefix)
    assert code == 0 and err == "" and out == format_text(bisect_runs(db, revisions)) + "\n"
    code, out, err = _capture(prefix + ["--json", "--task", "queue", "--mode", "solo"])
    assert code == 0 and out == canon(bisect_runs(db, revisions, "queue", "solo")) + "\n"
    code, out, err = _capture(prefix + ["--strict"])
    assert code == 1 and err == "" and "reason=flip" in out
    target = db.parent / "nested" / "bisect.json"
    code, out, err = _capture(prefix + ["--json", "--strict", "--out", str(target), "--task", "queue", "--mode", "solo"])
    assert code == 0 and out == "" and err == ""
    assert target.read_text(encoding="utf-8") == canon(bisect_runs(db, revisions, "queue", "solo")) + "\n"
    invalid = ([], prefix[:2], prefix + ["--min-repeats", "0"], prefix + ["--max-steps", "65"],
               prefix + ["--min-agreement", "2"], prefix + ["--out", str(db)], prefix + ["--task", ""])
    for argv in invalid:
        code, out, err = _capture(argv)
        assert code == 2 and out == "" and "error:" in err


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    reports: list[str] = []
    db = revisions = root / "unused"
    for seed in range(4):
        db, revisions = root / f"happy-{seed}.db", root / f"happy-{seed}.json"
        _write_store(db, revisions, _happy_cases(), seed)
        report = bisect_runs(db, revisions)
        _expect_happy(report)
        reports.append(canon(report))
    assert len(set(reports)) == 1
    saved, mapped = db.read_bytes(), revisions.read_bytes()
    weak = bisect_runs(db, revisions, "api", "team", min_confidence=0.9)["suites"][0]
    assert weak["reason"] == "low_confidence" and weak["flip"]["revision"] == "r5"
    bounded = bisect_runs(db, revisions, "api", "team", max_steps=2)["suites"][0]
    assert bounded["reason"] == "step_bound" and bounded["flip"] is None and bounded["probes"] == ["r0", "r7"] and bounded["bracket"]["high_revision"] == "r7" and bisect_runs(db, revisions, "queue", "solo")["ok"] is True
    assert bisect_runs(db, revisions, task="missing")["suite_count"] == 0
    assert db.read_bytes() == saved and revisions.read_bytes() == mapped
    _dst_shapes(root)
    _dst_faults(root, db, revisions)
    _dst_cli(db, revisions)


if __name__ == "__main__":
    raise SystemExit(main())
