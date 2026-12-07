from __future__ import annotations

import argparse
import itertools
import json
import math
import random
import sqlite3
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from fractions import Fraction
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
DEFAULT_SEED = 42
DEFAULT_SAMPLES = 2000
DEFAULT_CONFIDENCE = 0.95
MAX_RUNS = 100_000
MAX_TASKS = 1024
MAX_SAMPLES = 10_000
MAX_DRAWS = 10_000_000
MAX_SEED = (1 << 64) - 1
EXACT_LIMIT = 16


@dataclass
class Counts:
    measured: int = 0
    passed: int = 0
    unmeasured: int = 0

    def add(self, reward: object) -> None:
        assert 0 <= self.passed <= self.measured and self.measured + self.unmeasured < MAX_RUNS
        if reward is None:
            self.unmeasured += 1
        elif type(reward) in (int, float) and isinstance(reward, (int, float)) and math.isfinite(reward):
            self.measured += 1
            self.passed += int(reward == 1)
        else:
            raise ValueError("invalid run reward: expected a finite number or NULL")

    def rate(self) -> Fraction:
        assert 0 <= self.passed <= self.measured and self.measured > 0
        return Fraction(self.passed, self.measured)

    def report(self) -> dict[str, Any]:
        return {"runs": self.measured, "passed": self.passed, "unmeasured": self.unmeasured,
                "pass_rate": float(self.rate()) if self.measured else None}


@dataclass(frozen=True)
class Settings:
    seed: int = DEFAULT_SEED
    samples: int = DEFAULT_SAMPLES
    confidence: float = DEFAULT_CONFIDENCE

    def validate(self) -> None:
        if type(self.seed) is not int or not 0 <= self.seed <= MAX_SEED:
            raise ValueError(f"seed must be an integer between 0 and {MAX_SEED}")
        if type(self.samples) is not int or not 1 <= self.samples <= MAX_SAMPLES:
            raise ValueError(f"samples must be between 1 and {MAX_SAMPLES}")
        if not 0 < self.confidence < 1:
            raise ValueError("confidence must be between 0 and 1 (exclusive)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.significance",
        description="Compare mode pass rates using equally weighted matched tasks, not paired run IDs.",
        epilog="Bootstrap intervals measure between-task variation, not uncertainty of reruns within a task.",
    )
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--a", required=True, help="baseline mode")
    parser.add_argument("--b", required=True, help="comparison mode (delta = b - a)")
    parser.add_argument("--task", help="restrict to one task; a single task cannot support task-level inference")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--samples", "--resamples", type=int, default=DEFAULT_SAMPLES)
    parser.add_argument("--confidence", type=float, default=DEFAULT_CONFIDENCE)
    parser.add_argument("--strict", action="store_true",
                        help="exit 1 unless evidence is complete and the paired sign-flip test is significant")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _load_counts(db: Path, a: str, b: str, task: str | None) -> dict[str, dict[str, Counts]]:
    grouped: dict[str, dict[str, Counts]] = {a: {}, b: {}}
    with closing(store._readonly(db)) as conn:
        rows = conn.execute(
            "SELECT task,mode,reward FROM runs WHERE mode IN (?,?) AND (? IS NULL OR task=?) LIMIT ?",
            (a, b, task, task, MAX_RUNS + 1),
        )
        for index, (name, mode, reward) in enumerate(rows):
            if index >= MAX_RUNS:
                raise ValueError(f"significance exceeds {MAX_RUNS} runs; restrict --task")
            if not isinstance(name, str) or not name.strip() or mode not in grouped:
                raise ValueError("invalid task or mode in run record")
            counts = grouped[mode].setdefault(name, Counts())
            if len(grouped[mode]) > MAX_TASKS:
                raise ValueError(f"significance exceeds {MAX_TASKS} tasks per mode")
            counts.add(reward)
    return grouped


def _weights(deltas: Sequence[Fraction]) -> tuple[tuple[int, ...], int]:
    assert 0 < len(deltas) <= MAX_TASKS and all(-1 <= delta <= 1 for delta in deltas)
    scale = math.lcm(*(delta.denominator for delta in deltas))
    weights = tuple(delta.numerator * (scale // delta.denominator) for delta in deltas)
    assert scale >= 1 and all(abs(weight) <= scale for weight in weights)
    return weights, scale * len(weights)


def _quantile(ordered: Sequence[int], probability: float, denominator: int) -> float:
    assert 0 < len(ordered) <= MAX_SAMPLES and 0 <= probability <= 1 and denominator > 0
    position = probability * (len(ordered) - 1)
    lower, upper = math.floor(position), math.ceil(position)
    low, high = ordered[lower] / denominator, ordered[upper] / denominator
    return low + (position - lower) * (high - low)


def _bootstrap(weights: tuple[int, ...], denominator: int, settings: Settings) -> list[float]:
    assert 2 <= len(weights) <= MAX_TASKS and denominator > 0
    assert len(weights) * settings.samples <= MAX_DRAWS
    rng = random.Random(settings.seed)
    draws = sorted(sum(rng.choices(weights, k=len(weights))) for _ in range(settings.samples))
    tail = (1 - settings.confidence) / 2
    low = _quantile(draws, tail, denominator)
    high = _quantile(draws, 1 - tail, denominator)
    assert -1 <= low <= high <= 1
    return [low, high]


def _sign_test(weights: Sequence[int]) -> float:
    assert 0 < len(weights) <= MAX_TASKS
    positive = sum(weight > 0 for weight in weights)
    negative = sum(weight < 0 for weight in weights)
    count = positive + negative
    tail = sum(math.comb(count, k) for k in range(min(positive, negative) + 1))
    return min(1.0, (2 * tail) / (1 << count))


def _sign_flip(weights: Sequence[int], settings: Settings) -> dict[str, Any]:
    assert 0 < len(weights) <= MAX_TASKS and len(weights) * settings.samples <= MAX_DRAWS
    magnitudes = tuple(abs(weight) for weight in weights if weight)
    observed = abs(sum(weights))
    count = len(magnitudes)
    if count <= EXACT_LIMIT:
        draws = 1 << count
        extreme = sum(
            abs(sum(sign * value for sign, value in zip(signs, magnitudes, strict=True))) >= observed
            for signs in itertools.product((-1, 1), repeat=count)
        )
        return {"method": "exact", "draws": draws, "p_two_sided": extreme / draws}
    rng = random.Random(settings.seed ^ 0x9E3779B97F4A7C15)
    extreme = sum(
        abs(sum(value if rng.getrandbits(1) else -value for value in magnitudes)) >= observed
        for _ in range(settings.samples)
    )
    return {"method": "monte_carlo", "draws": settings.samples,
            "p_two_sided": (extreme + 1) / (settings.samples + 1)}


def _paired_stats(deltas: Sequence[Fraction], settings: Settings) -> dict[str, Any]:
    assert len(deltas) <= MAX_TASKS
    if len(deltas) * settings.samples > MAX_DRAWS:
        raise ValueError(f"resampling exceeds {MAX_DRAWS} task draws; reduce --samples")
    result: dict[str, Any] = {
        "pair_count": len(deltas), "pass_rate_delta": None, "bootstrap_ci": None,
        "positive_pairs": sum(delta > 0 for delta in deltas),
        "negative_pairs": sum(delta < 0 for delta in deltas),
        "tied_pairs": sum(delta == 0 for delta in deltas),
        "sign_test_p_two_sided": None, "sign_flip": None, "significant": False,
    }
    if not deltas:
        return result
    weights, denominator = _weights(deltas)
    result["pass_rate_delta"] = sum(weights) / denominator
    if len(deltas) < 2:
        return result
    result["bootstrap_ci"] = _bootstrap(weights, denominator, settings)
    result["sign_test_p_two_sided"] = _sign_test(weights)
    flip = _sign_flip(weights, settings)
    result["sign_flip"] = flip
    result["significant"] = flip["p_two_sided"] <= 1 - settings.confidence
    return result


def _summarize(grouped: dict[str, dict[str, Counts]], a: str, b: str, settings: Settings) -> dict[str, Any]:
    left, right = grouped[a], grouped[b]
    measured_a = {name for name, count in left.items() if count.measured}
    measured_b = {name for name, count in right.items() if count.measured}
    matched = sorted(measured_a & measured_b)
    missing = sorted((left.keys() | right.keys()) - set(matched))
    unmeasured = {"a": sum(count.unmeasured for count in left.values()),
                  "b": sum(count.unmeasured for count in right.values())}
    rates_a = tuple(left[name].rate() for name in matched)
    rates_b = tuple(right[name].rate() for name in matched)
    deltas = tuple(y - x for x, y in zip(rates_a, rates_b, strict=True))
    stats = _paired_stats(deltas, settings)
    stats["mean_task_pass_rate_a"] = float(sum(rates_a) / len(matched)) if matched else None
    stats["mean_task_pass_rate_b"] = float(sum(rates_b) / len(matched)) if matched else None
    findings = []
    if len(matched) < 2:
        findings.append("fewer than two measured task pairs")
    if missing:
        findings.append("tasks without a measured pair")
    if any(unmeasured.values()):
        findings.append("unmeasured runs excluded")
    return {
        "matched_tasks": matched,
        "unmatched_tasks": {"a_only": sorted(measured_a - measured_b),
                            "b_only": sorted(measured_b - measured_a),
                            "neither_measured": sorted(set(missing) - measured_a - measured_b)},
        "unmeasured_runs": unmeasured,
        "per_task": {name: {"a": left[name].report(), "b": right[name].report(),
                            "pass_rate_delta": float(delta)}
                     for name, delta in zip(matched, deltas, strict=True)},
        "overall": stats, "findings": findings, "complete": not findings,
        "ok": not findings and stats["significant"],
    }


def compare_significance(
    db: Path, a: str, b: str, task: str | None = None, settings: Settings | None = None,
) -> dict[str, Any]:
    assert isinstance(db, Path)
    if settings is None:
        settings = Settings()
    settings.validate()
    if not a.strip() or not b.strip() or a == b:
        raise ValueError("expected two distinct non-empty mode names")
    if task is not None and not task.strip():
        raise ValueError("task must be non-empty")
    report = _summarize(_load_counts(db, a, b, task), a, b, settings)
    return {"schema": SCHEMA, "a": a, "b": b, "task_filter": task,
            "seed": settings.seed, "samples": settings.samples, "confidence": settings.confidence,
            "pairing_unit": "task", "bootstrap_method": "paired_task_percentile",
            "assumptions": ["independent task pairs", "exchangeable arm labels under the sign-flip null",
                            "bootstrap reflects between-task variation, not within-task rerun uncertainty"],
            **report}


def _number(value: float | None) -> str:
    return "unmeasured" if value is None else f"{value:.6g}"


def format_text(report: Mapping[str, Any]) -> str:
    overall = report["overall"]
    interval = overall["bootstrap_ci"]
    flip = overall["sign_flip"]
    lines = [
        f"Repo suites significance: {report['b']} minus {report['a']}",
        f"Matched tasks: {overall['pair_count']} (equal task weight)",
        f"Mean pass-rate delta: {_number(overall['pass_rate_delta'])}",
        f"{report['confidence']:.1%} bootstrap CI: " + (
            "unmeasured" if interval is None else f"[{_number(interval[0])}, {_number(interval[1])}]"
        ),
        f"Paired sign test p: {_number(overall['sign_test_p_two_sided'])}",
        "Paired sign-flip p: " + ("unmeasured" if flip is None else
                                  f"{_number(flip['p_two_sided'])} ({flip['method']})"),
        f"Significant: {overall['significant']}; complete: {report['complete']}",
        f"Seed: {report['seed']}; bootstrap samples: {report['samples']}",
        "Assumptions: " + "; ".join(report["assumptions"]),
    ]
    lines.extend(f"Finding: {finding}" for finding in report["findings"])
    for arm, tasks in report["unmatched_tasks"].items():
        lines.append(f"Unmatched {arm}: {', '.join(tasks) or 'none'}")
    lines.append(f"Unmeasured runs: a={report['unmeasured_runs']['a']} b={report['unmeasured_runs']['b']}")
    for task, metrics in report["per_task"].items():
        lines.append(f"{task}: a={_number(metrics['a']['pass_rate'])} b={_number(metrics['b']['pass_rate'])} "
                     f"delta={_number(metrics['pass_rate_delta'])}")
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
    text = (canon(report) if args.json else format_text(report)) + "\n"
    if args.out is None:
        print(text, end="")
    else:
        if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
            raise ValueError("output must not overwrite the input database")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = Settings(args.seed, args.samples, args.confidence)
        report = compare_significance(args.db, args.a, args.b, args.task, settings)
        return _emit(args, report)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _seed_db(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    rows = []
    for index in range(8):
        for mode, rewards in (("a", [0] * (index + 1)), ("b", [1, 1, index % 2])):
            for rerun, reward in enumerate(rewards):
                rows.append((f"{index}-{mode}-{rerun}", f"task-{index}", mode, reward))
    rng.shuffle(rows)
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        conn.executemany("INSERT INTO runs(run_key,task,mode,reward) VALUES (?,?,?,?)", rows)


def _dst_stats(db: Path) -> None:
    settings = Settings(seed=1234, samples=400)
    report = compare_significance(db, "a", "b", settings=settings)
    stats = report["overall"]
    assert report == compare_significance(db, "a", "b", settings=settings)
    assert report["ok"] and report["complete"] and stats["pair_count"] == 8
    assert stats["pass_rate_delta"] == stats["mean_task_pass_rate_b"] == 5 / 6
    assert stats["mean_task_pass_rate_a"] == 0 and stats["positive_pairs"] == 8
    assert stats["sign_test_p_two_sided"] == 2 / 256
    assert stats["sign_flip"] == {"method": "exact", "draws": 256, "p_two_sided": 2 / 256}
    low, high = stats["bootstrap_ci"]
    assert 2 / 3 <= low < 5 / 6 < high <= 1
    reverse = compare_significance(db, "b", "a", settings=settings)["overall"]
    assert reverse["pass_rate_delta"] == -stats["pass_rate_delta"]
    assert reverse["sign_flip"] == stats["sign_flip"]
    assert math.isclose(reverse["bootstrap_ci"][0], -high)
    assert math.isclose(reverse["bootstrap_ci"][1], -low)
    single = compare_significance(db, "a", "b", "task-0", settings)["overall"]
    assert single["pair_count"] == 1 and single["pass_rate_delta"] == 2 / 3
    assert single["bootstrap_ci"] is None and single["sign_flip"] is None
    assert single["sign_test_p_two_sided"] is None and not single["significant"]


def _dst_signs() -> None:
    settings = Settings(seed=832, samples=400)
    tied = _paired_stats((Fraction(0), Fraction(0)), settings)
    assert tied["bootstrap_ci"] == [0, 0] and tied["sign_test_p_two_sided"] == 1
    assert tied["sign_flip"]["p_two_sided"] == 1 and not tied["significant"]
    balanced = _paired_stats((Fraction(1, 3), Fraction(-1, 3), Fraction(0)), settings)
    assert balanced["pass_rate_delta"] == 0 and balanced["tied_pairs"] == 1
    assert balanced["sign_flip"] == {"method": "exact", "draws": 4, "p_two_sided": 1}
    rng = random.Random(721)
    deltas = tuple(Fraction(rng.choice((1, 2)), 3) for _ in range(EXACT_LIMIT + 1))
    simulated = _paired_stats(deltas, settings)
    assert simulated == _paired_stats(deltas, settings)
    assert simulated["sign_flip"]["method"] == "monte_carlo"
    assert simulated["sign_flip"]["draws"] == settings.samples
    assert 1 / (settings.samples + 1) <= simulated["sign_flip"]["p_two_sided"] <= 1
    assert simulated["sign_test_p_two_sided"] == 2 / (1 << len(deltas))
    assert simulated["bootstrap_ci"][0] <= simulated["pass_rate_delta"] <= simulated["bootstrap_ci"][1]


def _dst_cli(db: Path, root: Path) -> None:
    prefix = ("--db", str(db), "--a", "a", "--b", "b", "--samples", "400", "--seed", "1234")
    code, output, errors = _capture(lambda: main((*prefix, "--json", "--strict")))
    assert code == 0 and errors == "" and json.loads(output)["ok"]
    assert output == canon(json.loads(output)) + "\n"
    target = root / "nested" / "report.json"
    assert _capture(lambda: main((*prefix, "--json", "--out", str(target)))) == (0, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, text, errors = _capture(lambda: main(prefix))
    assert code == 0 and errors == "" and "Paired sign-flip p:" in text and "bootstrap CI:" in text
    code, text, errors = _capture(lambda: main(("--help",)))
    assert code == 0 and errors == "" and all(flag in text for flag in ("--strict", "--out", "--json"))
    for extra in (("--samples", "0"), ("--samples", str(MAX_SAMPLES + 1)), ("--confidence", "nan"),
                  ("--confidence", "1"), ("--seed", "-1"), ("--b", "a"), ("--out", str(db)),
                  ("--out", str(root)), ("--db", str(root / "missing.db"))):
        code, text, errors = _capture(lambda extra=extra: main((*prefix, *extra)))
        assert code == 2 and text == "" and "error:" in errors
    assert not (root / "missing.db").exists()
    code, output, errors = _capture(lambda: main((*prefix, "--task", "task-0", "--strict", "--json")))
    assert code == 1 and errors == "" and not json.loads(output)["complete"]


def _dst_faults(db: Path, root: Path) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES ('miss','task-0','b',NULL)")
        conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES ('odd','only-a','a',1)")
        conn.execute("INSERT INTO runs(run_key,task,mode,reward) VALUES ('none','only-null','b',NULL)")
    original = db.read_bytes()
    prefix = ("--db", str(db), "--a", "a", "--b", "b", "--json", "--samples", "400")
    code, output, errors = _capture(lambda: main(prefix))
    report = json.loads(output)
    assert code == 0 and errors == "" and not report["ok"] and report["overall"]["significant"]
    assert report["unmeasured_runs"] == {"a": 0, "b": 2}
    assert report["unmatched_tasks"] == {"a_only": ["only-a"], "b_only": [], "neither_measured": ["only-null"]}
    assert report["overall"]["pass_rate_delta"] == 5 / 6
    assert _capture(lambda: main((*prefix, "--strict"))) == (1, output, "")
    empty = compare_significance(db, "a", "b", "missing")
    assert not empty["ok"] and empty["overall"]["pass_rate_delta"] is None
    assert db.read_bytes() == original
    bad = root / "corrupt.db"
    bad.write_bytes(b"not a database")
    code, output, errors = _capture(lambda: main((*prefix, "--db", str(bad))))
    assert code == 2 and output == "" and "error:" in errors
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE runs SET reward='invalid' WHERE run_key='miss'")
    code, output, errors = _capture(lambda: main(prefix))
    assert code == 2 and output == "" and "invalid run reward" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="significance-", dir=root) as directory:
        workspace = Path(directory)
        db = workspace / "runs.db"
        _seed_db(db, 2026)
        original = db.read_bytes()
        _dst_stats(db)
        _dst_signs()
        _dst_cli(db, workspace)
        assert db.read_bytes() == original
        _dst_faults(db, workspace)


if __name__ == "__main__":
    raise SystemExit(main())
