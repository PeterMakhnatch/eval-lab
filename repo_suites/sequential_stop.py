from __future__ import annotations

import argparse
import json
import math
import random
import sqlite3
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

from . import store
from .rt_common import canon

SCHEMA = 1
MAX_RUNS = 100_000
MAX_FIXED_TRIALS = 50_000
DEFAULT_FIXED_TRIALS = 50

_RUNS_SQL = """
    SELECT r.task, r.mode, r.reward, r.chain_ok, r.failures_json,
           MIN(s.model), MAX(s.model), COUNT(s.model), COUNT(*)
    FROM runs r JOIN seats s USING(run_key)
    WHERE r.run_key IN (SELECT run_key FROM seats WHERE model IN (:a, :b))
      AND (:task IS NULL OR r.task = :task)
      AND (:mode IS NULL OR r.mode = :mode)
    GROUP BY r.rowid ORDER BY r.rowid LIMIT :limit
"""

Outcome = bool | None
Suite = tuple[str, str]
Execute = Callable[[str, Mapping[str, Any]], Iterable[Sequence[Any]]]


@dataclass(frozen=True)
class Options:
    a: str
    b: str
    task: str | None = None
    mode: str | None = None
    p0: float = 0.5
    p1: float = 0.75
    alpha: float = 0.05
    beta: float = 0.1
    fixed_trials: int = DEFAULT_FIXED_TRIALS


@dataclass
class Arms:
    a: list[Outcome] = field(default_factory=list)
    b: list[Outcome] = field(default_factory=list)
    excluded_runs: int = 0


@dataclass(frozen=True)
class Boundaries:
    win: float
    loss: float
    upper: float
    lower: float


def _validate(options: Options) -> None:
    for name in (options.a, options.b, options.task, options.mode):
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise ValueError("model names and filters must be non-empty text")
    if not options.a or not options.b or options.a == options.b:
        raise ValueError("two distinct models are required")
    if not 0 < options.p0 < options.p1 < 1:
        raise ValueError("require 0 < p0 < p1 < 1")
    if not (0 < options.alpha < 1 and 0 < options.beta < 1 and options.alpha + options.beta < 1):
        raise ValueError("alpha and beta must be positive and sum to less than 1")
    if type(options.fixed_trials) is not int or not 1 <= options.fixed_trials <= MAX_FIXED_TRIALS:
        raise ValueError(f"fixed trials per model must be between 1 and {MAX_FIXED_TRIALS}")


def _boundaries(options: Options) -> Boundaries:
    result = Boundaries(
        win=math.log(options.p1) - math.log(options.p0),
        loss=math.log1p(-options.p1) - math.log1p(-options.p0),
        upper=math.log1p(-options.beta) - math.log(options.alpha),
        lower=math.log(options.beta) - math.log1p(-options.alpha),
    )
    if not (result.win > 0 > result.loss and result.upper > 0 > result.lower):
        raise ValueError("hypotheses or error rates are too close for floating-point boundaries")
    return result


def _outcome(reward: Any, chain_ok: Any, failures_json: Any) -> Outcome:
    if reward is None or chain_ok == 0:
        return None
    if failures_json is not None:
        failures = json.loads(failures_json)
        if not isinstance(failures, list) or not all(isinstance(failure, str) for failure in failures):
            raise ValueError("invalid run failures in store")
        if any(failure.startswith("exception:") for failure in failures):
            return None
    if type(reward) not in (int, float) or reward not in (0, 1):
        raise ValueError("sequential stop requires binary rewards (0 or 1), or NULL for unmeasured")
    return reward == 1


def _load(execute: Execute, options: Options) -> dict[Suite, Arms]:
    grouped: dict[Suite, Arms] = {}
    params = {"a": options.a, "b": options.b, "task": options.task, "mode": options.mode,
              "limit": MAX_RUNS + 1}
    for index, row in enumerate(execute(_RUNS_SQL, params)):
        if index >= MAX_RUNS:
            raise ValueError(f"comparison exceeds {MAX_RUNS} runs; restrict --task or --mode")
        task, mode, reward, chain_ok, failures, first, last, named, seats = row
        if not isinstance(task, str) or not task or not isinstance(mode, str) or not mode:
            raise ValueError("each run must have a task and mode")
        arms = grouped.setdefault((task, mode), Arms())
        assert 0 <= named <= seats
        if first != last or named != seats:
            arms.excluded_runs += 1
            continue
        assert first in (options.a, options.b)
        target = arms.a if first == options.a else arms.b
        target.append(_outcome(reward, chain_ok, failures))
    return grouped


def _decision(arms: Arms, options: Options, bounds: Boundaries) -> dict[str, Any]:
    assert len(arms.a) + len(arms.b) + arms.excluded_runs <= MAX_RUNS
    limit = min(len(arms.a), len(arms.b), options.fixed_trials)
    wins = losses = ties = unmeasured = used = 0
    ratio = 0.0
    decision, reason = "continue", "awaiting-trials"
    for index in range(limit):
        a, b = arms.a[index], arms.b[index]
        used += 1
        if a is None or b is None:
            unmeasured += 1
        elif a == b:
            ties += 1
        elif b:
            wins += 1
        else:
            losses += 1
        ratio = wins * bounds.win + losses * bounds.loss
        if ratio >= bounds.upper:
            decision, reason = "stop-accept", "upper-boundary"
            break
        if ratio <= bounds.lower:
            decision, reason = "stop-reject", "lower-boundary"
            break
        if used == options.fixed_trials:
            decision, reason = "stop-reject", "fixed-plan-exhausted"
    assert used == wins + losses + ties + unmeasured <= options.fixed_trials
    assert used <= min(len(arms.a), len(arms.b))
    stopped = decision != "continue"
    planned = 2 * options.fixed_trials
    observed = min(len(arms.a), options.fixed_trials) + min(len(arms.b), options.fixed_trials)
    saved = planned - 2 * used if stopped else 0
    remaining = planned - observed
    assert 0 <= remaining <= planned - 2 * used
    return {
        "decision": decision, "reason": reason, "log_likelihood_ratio": ratio,
        "a_trials": len(arms.a), "b_trials": len(arms.b),
        "a_unmeasured": arms.a.count(None), "b_unmeasured": arms.b.count(None),
        "excluded_runs": arms.excluded_runs,
        "pairs_used": used, "b_wins": wins, "a_wins": losses, "ties": ties,
        "unmeasured_pairs": unmeasured,
        "trials_used": 2 * used, "fixed_plan_trials": planned,
        "trials_saved": saved, "trials_still_avoidable": remaining if stopped else 0,
        "trials_past_stop": observed - 2 * used if stopped else 0,
        "trials_remaining_in_plan": remaining,
    }


def _collect(execute: Execute, options: Options) -> dict[str, Any]:
    _validate(options)
    bounds = _boundaries(options)
    grouped = _load(execute, options)
    suites: list[dict[str, Any]] = []
    for (task, mode), arms in sorted(grouped.items()):
        row = _decision(arms, options, bounds)
        suites.append({"task": task, "mode": mode, "a": options.a, "b": options.b, **row})
    counts = {key: sum(row["decision"] == key for row in suites)
              for key in ("continue", "stop-accept", "stop-reject")}
    assert sum(counts.values()) == len(suites)
    return {
        "schema": SCHEMA, "options": asdict(options), "boundaries": asdict(bounds),
        "hypothesis": "p = P(B wins | discordant measured pair)",
        "trial_order": "within each arm, store insertion order; pair by ordinal, not seed",
        "error_rates": "nominal Wald boundaries; plan exhaustion is not evidence for H0",
        "suite_count": len(suites), "decisions": counts, "suites": suites,
        "fixed_plan_trials": sum(row["fixed_plan_trials"] for row in suites),
        "trials_saved": sum(row["trials_saved"] for row in suites),
        "trials_still_avoidable": sum(row["trials_still_avoidable"] for row in suites),
        "ok": bool(suites) and counts["stop-accept"] == len(suites),
    }


def analyze_sequential_stop(db_path: Path, options: Options) -> dict[str, Any]:
    assert isinstance(db_path, Path) and isinstance(options, Options)
    with closing(store._readonly(db_path)) as conn:
        conn.execute("BEGIN")
        return _collect(conn.execute, options)


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} suites={report['suite_count']} ok={report['ok']} "
        f"fixed_plan_trials={report['fixed_plan_trials']} trials_saved={report['trials_saved']} "
        f"trials_still_avoidable={report['trials_still_avoidable']}",
        str(report["hypothesis"]), str(report["trial_order"]), str(report["error_rates"]),
    ]
    for row in report["suites"]:
        lines.append(
            f"task={row['task']} mode={row['mode']} a={row['a']} b={row['b']} "
            f"decision={row['decision']} reason={row['reason']} "
            f"llr={row['log_likelihood_ratio']:.6f} pairs_used={row['pairs_used']} "
            f"b_wins={row['b_wins']} a_wins={row['a_wins']} ties={row['ties']} "
            f"unmeasured_pairs={row['unmeasured_pairs']} excluded_runs={row['excluded_runs']} "
            f"trials_used={row['trials_used']} fixed_plan_trials={row['fixed_plan_trials']} "
            f"trials_saved={row['trials_saved']} trials_still_avoidable={row['trials_still_avoidable']}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.sequential_stop",
        description="Bounded sequential probability ratio test of model B against model A per task and mode.",
        epilog="Append independent trials in planned order within each arm. Pair by ordinal, not seed. "
               "Use homogeneous model runs only. Ties and unmeasured pairs consume plan slots but add no evidence. "
               "Savings assume stopping at the first boundary; plan exhaustion rejects acceptance, not H0.",
    )
    parser.add_argument("--db", type=Path, required=True, help="repo_suites store database (read only)")
    parser.add_argument("--a", "--model-a", required=True, help="baseline model")
    parser.add_argument("--b", "--model-b", required=True, help="candidate model")
    parser.add_argument("--task", help="only this task")
    parser.add_argument("--mode", help="only this mode")
    parser.add_argument("--p0", type=float, default=0.5, help="null B win probability among discordant pairs")
    parser.add_argument("--p1", type=float, default=0.75, help="alternative B win probability among discordant pairs")
    parser.add_argument("--alpha", type=float, default=0.05, help="nominal type I error")
    parser.add_argument("--beta", type=float, default=0.1, help="nominal type II error before truncation")
    parser.add_argument("--fixed-trials", "--max-trials", type=int, default=DEFAULT_FIXED_TRIALS,
                        help="fixed-sample plan and cap, in trials per model per suite")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every suite accepts B and a suite exists")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write report to this file instead of stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        options = Options(args.a, args.b, args.task, args.mode, args.p0, args.p1,
                          args.alpha, args.beta, args.fixed_trials)
        report = analyze_sequential_stop(args.db, options)
        text = canon(report) if args.json else format_text(report)
        if args.out is None:
            print(text)
        else:
            if args.out.resolve() == args.db.resolve() or (args.out.exists() and args.out.samefile(args.db)):
                raise ValueError("--out must not overwrite the database")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text + "\n", encoding="utf-8")
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    return int(args.strict and not report["ok"])


def _insert(conn: sqlite3.Connection, task: str, mode: str, model: str, reward: int | None,
            failure: str | None = None, mixed: bool = False) -> None:
    key = f"{conn.execute('SELECT COUNT(*) FROM runs').fetchone()[0]:04d}"
    conn.execute("INSERT INTO runs(run_key,task,mode,reward,failures_json) VALUES (?,?,?,?,?)",
                 (key, task, mode, reward, canon([failure] if failure else [])))
    conn.executemany("INSERT INTO seats(run_key,seat,model) VALUES (?,?,?)",
                     ((key, "one", model), (key, "two", "other" if mixed else model)))


def _dst_seed(db: Path, seed: int) -> None:
    rng = random.Random(seed)
    cases: tuple[tuple[str, str, Sequence[tuple[int | None, int | None]]], ...] = (
        ("gain", "solo", [(0, 1)] * 8 + [(1, 0)] * 12),
        ("gain", "team", [(1, 0)] * 10),
        ("tie", "solo", [(1, 1)] * 20),
        ("pending", "team", [(None, 1), (0, 0), (0, 1)]),
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        store._init_db(conn)
        for task, mode, pairs in cases:
            for a, b in pairs:
                pair = [("A", a), ("B", b)]
                rng.shuffle(pair)
                for model, reward in pair:
                    _insert(conn, task, mode, model, reward)
        _insert(conn, "pending", "team", "A", 0, "exception:TimeoutError")
        _insert(conn, "pending", "team", "B", 1)
        _insert(conn, "pending", "team", "B", 1)
        _insert(conn, "pending", "team", "B", 1, mixed=True)
        _insert(conn, "only", "solo", "A", 1)


def _dst_decisions(db: Path) -> None:
    options = Options("A", "B", fixed_trials=20)
    report = analyze_sequential_stop(db, options)
    rows = {(row["task"], row["mode"]): row for row in report["suites"]}
    accept = rows["gain", "solo"]
    assert accept["decision"] == "stop-accept" and accept["reason"] == "upper-boundary"
    assert accept["pairs_used"] == accept["b_wins"] == 8
    assert accept["trials_saved"] == accept["trials_past_stop"] == 24
    assert accept["trials_still_avoidable"] == 0
    reject = rows["gain", "team"]
    assert reject["decision"] == "stop-reject" and reject["reason"] == "lower-boundary"
    assert reject["pairs_used"] == reject["a_wins"] == 4
    assert reject["trials_saved"] == 32 and reject["trials_still_avoidable"] == 20
    exhausted = rows["tie", "solo"]
    assert exhausted["decision"] == "stop-reject" and exhausted["reason"] == "fixed-plan-exhausted"
    assert exhausted["ties"] == 20 and exhausted["log_likelihood_ratio"] == exhausted["trials_saved"] == 0
    pending = rows["pending", "team"]
    assert pending["decision"] == "continue" and pending["pairs_used"] == 4
    assert pending["a_unmeasured"] == pending["unmeasured_pairs"] == 2
    assert pending["b_wins"] == pending["ties"] == pending["excluded_runs"] == 1
    assert pending["a_trials"] == 4 and pending["b_trials"] == 5
    assert rows["only", "solo"]["pairs_used"] == 0
    assert report["decisions"] == {"continue": 2, "stop-accept": 1, "stop-reject": 2}
    assert report["trials_saved"] == 56 and report["trials_still_avoidable"] == 20
    assert not report["ok"] and report["fixed_plan_trials"] == 200
    flipped = analyze_sequential_stop(db, Options("B", "A", "gain", "team", fixed_trials=20))
    assert flipped["ok"] and flipped["suites"][0]["b_wins"] == 8


def _dst_prefixes() -> None:
    options = Options("A", "B", fixed_trials=20)
    bounds = _boundaries(options)
    rng = random.Random(1103)
    for direction in (True, False):
        a: list[Outcome] = [not direction] * 10 + [rng.choice((True, False)) for _ in range(10)]
        b: list[Outcome] = [direction] * 10 + [rng.choice((True, False)) for _ in range(10)]
        stop = None
        for length in range(21):
            row = _decision(Arms(a[:length], b[:length]), options, bounds)
            if row["decision"] == "continue":
                assert stop is None and row["pairs_used"] == length
            elif stop is None:
                stop = row
            else:
                for key in ("decision", "reason", "pairs_used", "log_likelihood_ratio", "trials_saved"):
                    assert row[key] == stop[key]
            assert row["trials_saved"] == row["trials_past_stop"] + row["trials_still_avoidable"]
        assert stop is not None and stop["decision"] == ("stop-accept" if direction else "stop-reject")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    return code, out.getvalue(), err.getvalue()


def _dst_cli(db: Path, root: Path) -> None:
    args = ["--db", str(db), "--a", "A", "--b", "B", "--fixed-trials", "20"]
    code, output, errors = _capture(["--help"])
    assert code == 0 and not errors and all(flag in output for flag in ("--json", "--strict", "--out", "--p0"))
    code, output, errors = _capture([*args, "--json"])
    assert code == 0 and not errors and output == canon(json.loads(output)) + "\n"
    assert _capture([*args, "--json", "--strict"]) == (1, output, "")
    accept_args = [*args, "--task", "gain", "--mode", "solo", "--strict", "--json"]
    code, output, errors = _capture(accept_args)
    assert code == 0 and not errors and json.loads(output)["ok"]
    target = root / "reports" / "result.json"
    assert _capture([*accept_args, "--out", str(target)]) == (0, "", "")
    assert target.read_text(encoding="utf-8") == output
    code, output, errors = _capture([*args, "--task", "absent", "--strict"])
    assert code == 1 and not errors and "suites=0" in output
    for bad in (("--p0", "nan"), ("--p1", "0.5"), ("--alpha", "inf"), ("--beta", "0.99"),
                ("--fixed-trials", "0"), ("--fixed-trials", str(MAX_FIXED_TRIALS + 1)),
                ("--b", "A"), ("--out", str(db)), ("--db", str(root / "missing.db"))):
        code, output, errors = _capture([*args, *bad])
        assert code == 2 and not output and "error:" in errors
    assert not (root / "missing.db").exists()


def _dst_faults(db: Path, root: Path) -> None:
    options = Options("A", "B", fixed_trials=20)
    with closing(store._readonly(db)) as conn:
        expected = _collect(conn.execute, options)
        rng = random.Random(8921)
        for _ in range(8):
            fail_row = rng.randrange(10)

            def faulty(sql: str, params: Mapping[str, Any], fail_row: int = fail_row) -> Iterable[Sequence[Any]]:
                for index, row in enumerate(conn.execute(sql, params)):
                    if index == fail_row:
                        raise sqlite3.OperationalError("injected read failure")
                    yield row

            try:
                _collect(faulty, options)
            except sqlite3.OperationalError as exc:
                assert str(exc) == "injected read failure"
            else:
                raise AssertionError("partial read was accepted")
        assert _collect(conn.execute, options) == expected
    corrupt = root / "corrupt.db"
    corrupt.write_bytes(b"invalid SQLite database")
    args = ("--db", str(corrupt), "--a", "A", "--b", "B", "--json")
    code, output, errors = _capture(args)
    assert code == 2 and not output and "error:" in errors
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE runs SET reward=0.5 WHERE rowid=1")
    code, output, errors = _capture(("--db", str(db), "--a", "A", "--b", "B"))
    assert code == 2 and not output and "binary rewards" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rs-sequential-stop-", dir=root) as raw:
        scratch = Path(raw)
        db = scratch / "store.db"
        _dst_seed(db, 2026)
        original = db.read_bytes()
        _dst_prefixes()
        _dst_decisions(db)
        _dst_cli(db, scratch)
        assert db.read_bytes() == original
        _dst_faults(db, scratch)


if __name__ == "__main__":
    raise SystemExit(main())
