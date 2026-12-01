from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import random
import stat
import tempfile
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

from ._protocol import PROTOCOL_CHECKS
from .codec import ADMIN_CLOSE_RESERVE, MAX_WORLD_LOG_BYTES, canonical_json, parse_events_jsonl
from .server import CoordWorld

MAX_DIRS = MAX_TRIALS = 4096
MAX_ENTRIES, MAX_JSON_BYTES = 8192, 1024 * 1024
USAGE_FIELDS = ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd")
METRICS = (("cost_usd", ("cost_usd",)), ("tokens_in", ("n_input_tokens", "n_cache_tokens")), ("tokens_out", ("n_output_tokens",)))


class VirtualClock:
    now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        assert isinstance(dt, (int, float)) and not isinstance(dt, bool) and math.isfinite(dt) and dt >= 0
        self.now = round(self.now + dt, 6)

    def set(self, t: float) -> None:
        assert isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t)
        self.now = round(float(t), 6)


def _check(name: str, status: str, detail: str, **extra: Any) -> dict[str, Any]:
    assert status in ("pass", "fail", "unmeasured")
    return {"name": name, "status": status, "detail": detail, **extra}


def _report(seed: int, checks: list[dict[str, Any]]) -> dict[str, Any]:
    verdict = "fail" if any(check["status"] == "fail" for check in checks) else ("unmeasured" if any(check["status"] == "unmeasured" for check in checks) else "pass")
    return {"ok": verdict == "pass", "verdict": verdict, "seed": seed, "checks": checks}


def _read(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        info, data = os.fstat(stream.fileno()), stream.read(limit + 1)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit or len(data) > limit:
            raise ValueError("file_too_large_or_not_regular")
        return data


def _json(path: Path) -> Any:
    try:
        return json.loads(_read(path, MAX_JSON_BYTES).decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(ValueError("non_finite_number")))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None


def _number(value: Any, *, nonnegative: bool = False) -> float | None:
    return None if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) else (float(value) if not nonnegative or value >= 0 else None)


def _reward(result: dict[str, Any], reward_doc: Any) -> float | None:
    verifier = result.get("verifier_result")
    verifier = verifier if isinstance(verifier, Mapping) else {}
    rewards = verifier.get("rewards")
    value = rewards.get("reward") if isinstance(rewards, Mapping) and "reward" in rewards else (next(iter(rewards.values())) if isinstance(rewards, Mapping) and len(rewards) == 1 else verifier.get("reward"))
    if value is None:
        value = reward_doc.get("reward") if isinstance(reward_doc, Mapping) and "reward" in reward_doc else (next(iter(reward_doc.values())) if isinstance(reward_doc, Mapping) and len(reward_doc) == 1 else reward_doc)
    return None if (reward := _number(value)) is None or reward == -1.0 or result.get("reward_valid") is False else reward


def _usage(result: dict[str, Any]) -> dict[str, float]:
    source = result.get("agent_result")
    rows = [] if isinstance(source, Mapping) else (result.get("step_results") if isinstance(result.get("step_results"), list) else result.get("seat_results"))
    sources = [source] if isinstance(source, Mapping) else ([row.get("agent_result") for row in rows[:MAX_TRIALS] if isinstance(row, Mapping)] if isinstance(rows, list) else [])
    clean = [{field: value for field in USAGE_FIELDS if (value := _number(item.get(field), nonnegative=True)) is not None} for item in sources if isinstance(item, Mapping)]
    return {field: sum(item[field] for item in clean if field in item) for field in USAGE_FIELDS if any(field in item for item in clean)}


def _discover(root: Path) -> tuple[list[dict[str, Any]], list[Path]]:
    trials, logs, stack, visited = [], [], [(root, 0)], 0
    while stack:
        path, depth = stack.pop()
        visited += 1
        assert visited <= MAX_DIRS
        with os.scandir(path) as scan:
            entries = sorted(itertools.islice(scan, MAX_ENTRIES + 1), key=lambda entry: entry.name)
        assert len(entries) <= MAX_ENTRIES
        dirs = [entry for entry in entries if entry.is_dir(follow_symlinks=False)]
        dir_names = {entry.name for entry in dirs}
        files = {entry.name for entry in entries if entry.is_file(follow_symlinks=False)}
        if "verifier" in dir_names and (path / "verifier" / "events.jsonl").is_file() and not (path / "verifier" / "events.jsonl").is_symlink():
            logs.append(path / "verifier" / "events.jsonl")
        result = _json(path / "result.json") if "result.json" in files else None
        config = _json(path / "config.json") if "config.json" in files else None
        complete = isinstance(result, dict) and "trial_name" in result and ("task_name" in result or "task_id" in result) and "n_total_trials" not in result
        unfinished = "result.json" not in files and isinstance(config, dict) and "trial_name" in config and "task" in config
        reward_only = "result.json" not in files and "config.json" not in files and "verifier" in dir_names and (path / "verifier" / "reward.json").is_file() and not (path / "verifier" / "reward.json").is_symlink()
        if complete or unfinished or reward_only:
            result, config = (result if isinstance(result, dict) else {}), (config if isinstance(config, dict) else {})
            raw_task = config.get("task")
            task = raw_task if isinstance(raw_task, Mapping) else {}
            key = result.get("task_name") or task.get("name") or task.get("path") or path.name.split("__", 1)[0]
            trials.append({"task": str(key), "reward": _reward(result, _json(path / "verifier" / "reward.json") if "verifier" in dir_names else None), "usage": _usage(result)})
            assert len(trials) <= MAX_TRIALS
        elif depth < 4:
            stack.extend((Path(entry.path), depth + 1) for entry in reversed(dirs[:MAX_DIRS]))
    assert len(trials) <= MAX_TRIALS and visited <= MAX_DIRS
    return trials, sorted(logs, key=lambda item: str(item.relative_to(root)))


def _fisher(table: tuple[tuple[int, int], tuple[int, int]]) -> float:
    (a, b), (c, d) = table
    assert min(a, b, c, d) >= 0
    row, col, total = a + b, a + c, a + b + c + d
    denominator, observed = math.comb(total, row), math.comb(col, a) * math.comb(total - col, b)
    numerator = sum(weight for x in range(max(0, row - (total - col)), min(row, col) + 1) if (weight := math.comb(col, x) * math.comb(total - col, row - x)) <= observed)
    assert 0 <= numerator <= denominator
    return numerator / denominator


def _permutation(differences: list[float], seed: int, draws: int) -> float:
    count, observed = len(differences), abs(sum(differences))
    if observed == 0:
        return 1.0
    vectors, rng = range(1 << count) if count <= 12 else range(draws), random.Random(seed)
    extreme = sum(abs(sum(value if bits & (1 << index) else -value for index, value in enumerate(differences))) >= observed for vector in vectors for bits in (vector if count <= 12 else rng.getrandbits(count),))
    return extreme / (1 << count) if count <= 12 else (1 + extreme) / (1 + draws)


def _completeness(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> dict[str, Any]:
    if not a or not b:
        return _check("paired_task_completeness", "unmeasured", "a side has no trials", trials_a=len(a), trials_b=len(b))
    ca, cb = Counter(t["task"] for t in a), Counter(t["task"] for t in b)
    missing, extra = sorted((ca - cb).elements())[:10], sorted((cb - ca).elements())[:10]
    return _check("paired_task_completeness", "fail" if missing or extra else "pass", "task multiset comparison", missing=missing, extra=extra, trials_a=len(a), trials_b=len(b))


def _attrition(a: list[dict[str, Any]], b: list[dict[str, Any]], alpha: float) -> dict[str, Any]:
    ma, mb = sum(t["reward"] is not None for t in a), sum(t["reward"] is not None for t in b)
    table = ((ma, len(a) - ma), (mb, len(b) - mb))
    if not a or not b:
        return _check("attrition_parity", "unmeasured", "a side has no trials", table=table)
    p = _fisher(table)
    return _check("attrition_parity", "fail" if p < alpha else "pass", f"Fisher exact p={p:.6g}", p_value=p, alpha=alpha, table=table)


def _reward_null(a: list[dict[str, Any]], b: list[dict[str, Any]], seed: int, alpha: float, draws: int) -> dict[str, Any]:
    def means(trials: list[dict[str, Any]]) -> dict[str, float]:
        grouped: defaultdict[str, list[float]] = defaultdict(list)
        for trial in (item for item in trials if item["reward"] is not None):
            grouped[trial["task"]].append(trial["reward"])
        return {key: sum(values) / len(values) for key, values in grouped.items()}
    left, right = means(a), means(b)
    differences = [left[key] - right[key] for key in sorted(left.keys() & right.keys())]
    if len(differences) < 6:
        return _check("reward_permutation_null", "unmeasured", "fewer than 6 paired tasks", pairs=len(differences))
    p = _permutation(differences, seed, draws)
    return _check("reward_permutation_null", "fail" if p < alpha else "pass", f"paired sign-flip p={p:.6g}", p_value=p, alpha=alpha, pairs=len(differences), statistic=abs(sum(differences)) / len(differences))


def _detectors(path_a: Path, path_b: Path, alpha: float) -> dict[str, Any]:
    docs = [_json(path_a), _json(path_b)]
    valid = all(isinstance(doc, dict) and isinstance(doc.get("detector_names"), list) and len(doc.get("detector_names")) <= MAX_TRIALS and isinstance(doc.get("summary"), Mapping) and isinstance(doc.get("trials_scanned"), int) and not isinstance(doc.get("trials_scanned"), bool) and doc.get("trials_scanned") >= 0 for doc in docs)
    if not valid:
        return _check("detector_delta", "unmeasured", "detector report missing or unreadable")
    names_a, names_b = docs[0]["detector_names"], docs[1]["detector_names"]
    if names_a != names_b or not all(isinstance(name, str) for name in names_a + names_b):
        return _check("detector_delta", "fail", "detector names differ", detector_names_a=names_a, detector_names_b=names_b)
    results: list[dict[str, Any]] = []
    for name in names_a:
        rows = []
        for doc in docs:
            item = doc["summary"].get(name)
            flagged = item.get("trials_flagged") if isinstance(item, Mapping) else None
            if isinstance(flagged, bool) or not isinstance(flagged, int) or not 0 <= flagged <= doc["trials_scanned"]:
                return _check("detector_delta", "unmeasured", "detector report missing or unreadable")
            rows.append((flagged, doc["trials_scanned"] - flagged))
        p = _fisher((rows[0], rows[1]))
        results.append({"name": name, "p_value": p, "significant": p < alpha / max(1, len(names_a)), "table": rows})
    return _check("detector_delta", "fail" if any(item["significant"] for item in results) else "pass", "detector flag rate comparison", detectors=results, alpha=alpha / max(1, len(names_a)))


def _drift(a: list[dict[str, Any]], b: list[dict[str, Any]], tolerance: float) -> dict[str, Any]:
    def totals(trials: list[dict[str, Any]]) -> dict[str, float]:
        usage = [trial["usage"] for trial in trials if trial["reward"] is not None]
        return {name: sum(sum(item[key] for key in fields if key in item) for item in usage) for name, fields in METRICS if any(any(key in item for key in fields) for item in usage)}
    left, right = totals(a), totals(b)
    metrics: list[dict[str, Any]] = []
    for name in sorted(left.keys() & right.keys()):
        metrics.append({"metric": name, "a": left[name], "b": right[name], "relative_drift": abs(left[name] - right[name]) / largest if (largest := max(left[name], right[name])) else 0.0})
    if not metrics:
        return _check("cost_token_drift", "unmeasured", "no comparable usage metric")
    return _check("cost_token_drift", "fail" if any(item["relative_drift"] > tolerance for item in metrics) else "pass", "relative usage drift", metrics=metrics, drift_tolerance=tolerance)


def _hash_chain(logs_a: list[Path], logs_b: list[Path], root_a: Path, root_b: Path) -> dict[str, Any]:
    errors = []
    for side, root, logs in (("a", root_a, logs_a), ("b", root_b, logs_b)):
        for log in logs:
            try:
                parse_events_jsonl(_read(log, MAX_WORLD_LOG_BYTES + ADMIN_CLOSE_RESERVE))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                errors.append({"side": side, "path": str(log.relative_to(root)), "reason": str(exc)})
    if errors:
        return _check("hash_chain", "fail", "invalid event logs", errors=errors[:10])
    if not logs_a or not logs_b:
        return _check("hash_chain", "unmeasured", "a side has no event logs")
    return _check("hash_chain", "pass", "all event logs verify", event_logs_a=len(logs_a), event_logs_b=len(logs_b))


def run_aa_shakeout(dir_a: Any, dir_b: Any, *, seed: int = 0, alpha: float = 0.05, permutations: int = 10_000, drift_tolerance: float = 0.25, detectors_a: Any = None, detectors_b: Any = None) -> dict[str, Any]:
    assert isinstance(seed, int) and not isinstance(seed, bool) and isinstance(permutations, int) and not isinstance(permutations, bool) and permutations > 0 and 0 < alpha < 1 and math.isfinite(alpha) and drift_tolerance >= 0 and math.isfinite(drift_tolerance)
    root_a, root_b = Path(dir_a), Path(dir_b)
    (trials_a, logs_a), (trials_b, logs_b) = _discover(root_a), _discover(root_b)
    detector_a, detector_b = (Path(detectors_a) if detectors_a is not None else root_a / "detectors.json"), (Path(detectors_b) if detectors_b is not None else root_b / "detectors.json")
    checks = [_completeness(trials_a, trials_b), _attrition(trials_a, trials_b, alpha), _reward_null(trials_a, trials_b, seed, alpha, permutations), _detectors(detector_a, detector_b, alpha), _drift(trials_a, trials_b, drift_tolerance), _hash_chain(logs_a, logs_b, root_a, root_b)]
    return _report(seed, checks)


WorldFactory = Callable[[Path, VirtualClock], CoordWorld]
PROTOCOL_SEATS, CLI_SEATS = ("a1", "a2", "a3"), (2, 16)


def _stock_world(seats: tuple[str, ...], events: Path, clock: VirtualClock) -> CoordWorld:
    return CoordWorld({f"mem_token_{seat}": seat for seat in seats}, events, seats=list(seats), clock=clock)


def _protocol_checks(factory: WorldFactory, seed: int, root: Path) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for name, measure in PROTOCOL_CHECKS:
        try:
            status, detail = measure(factory, root / name, random.Random(f"{seed}:{name}"), VirtualClock)
        except Exception as exc:
            status, detail = "fail", f"raised {type(exc).__name__}"
        checks.append(_check(name, status, detail))
    assert [check["name"] for check in checks] == [name for name, _ in PROTOCOL_CHECKS]
    return checks


def run_protocol_shakeout(factory: WorldFactory | None = None, *, seed: int = 0, root: Path | None = None) -> dict[str, Any]:
    assert isinstance(seed, int) and not isinstance(seed, bool)
    build = factory if factory is not None else partial(_stock_world, PROTOCOL_SEATS)
    if root is not None:
        return _report(seed, _protocol_checks(build, seed, Path(root)))
    with tempfile.TemporaryDirectory(prefix="coordkit-protocol-") as scratch:
        return _report(seed, _protocol_checks(build, seed, Path(scratch)))


def _emit(report: dict[str, Any], as_json: bool) -> int:
    lines = [canonical_json(report)] if as_json else [f"{check['name']}: {check['status']} - {check['detail']}" for check in report["checks"]] + [f"verdict: {report['verdict']}"]
    print("\n".join(lines))
    return {"pass": 0, "fail": 1, "unmeasured": 3}[report["verdict"]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m coordkit.shakeout")
    subparsers = parser.add_subparsers(dest="command", required=True)
    aa = subparsers.add_parser("aa", help="compare two runs of the same arm")
    for side in ("a", "b"):
        aa.add_argument(f"dir_{side}", metavar=f"DIR_{side.upper()}")
    for name, default, kind in (("seed", 0, int), ("alpha", 0.05, float), ("permutations", 10_000, int), ("drift-tolerance", 0.25, float)):
        aa.add_argument(f"--{name}", type=kind, default=default)
    for side in ("a", "b"):
        aa.add_argument(f"--detectors-{side}", type=Path)
    aa.add_argument("--json", action="store_true")
    protocol = subparsers.add_parser("protocol", help="check the coordination protocol of a stock world")
    protocol.add_argument("--seed", type=int, default=0)
    protocol.add_argument("--seats", type=int, default=len(PROTOCOL_SEATS))
    protocol.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "aa":
        if not 0 < args.alpha < 1 or args.permutations <= 0 or args.drift_tolerance < 0 or not math.isfinite(args.drift_tolerance):
            parser.error("alpha, permutations, and drift tolerance are out of range")
        report = run_aa_shakeout(args.dir_a, args.dir_b, seed=args.seed, alpha=args.alpha, permutations=args.permutations, drift_tolerance=args.drift_tolerance, detectors_a=args.detectors_a, detectors_b=args.detectors_b)
        return _emit(report, args.json)
    if args.command == "protocol":
        if not CLI_SEATS[0] <= args.seats <= CLI_SEATS[1]:
            parser.error(f"--seats must be between {CLI_SEATS[0]} and {CLI_SEATS[1]}")
        seats = tuple(f"a{index}" for index in range(1, args.seats + 1))
        return _emit(run_protocol_shakeout(partial(_stock_world, seats), seed=args.seed), args.json)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
