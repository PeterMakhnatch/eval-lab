from __future__ import annotations

import argparse
import json
import math
import random
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from ._run_inputs import bounded_int, capture, rate_arg
from .rt_common import canon

MAX_RUNS = 100_000
MAX_BYTES = 32 << 20
MAX_COUNT = 10**12
MAX_SHARE = 0.90
Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Run:
    task: str
    run_id: str
    agent_count: int
    passed: bool
    output_tokens: int
    inter_agent_tokens: int
    inter_agent_messages: int
    turns: int | None
    verified: bool
    audit_clean: bool
    contributors: int
    largest_share: float
    trajectory_path: str | None


Arm = dict[str, list[_Run]]


def _unique(pairs: list[tuple[str, Any]]) -> Row:
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate JSON field")
    return row


def _records(path: Path) -> Iterator[Row]:
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError(f"expected a regular file of at most {MAX_BYTES} bytes: {path}")
    with path.open("rb") as stream:
        if path.suffix == ".json" or stream.peek(4096).lstrip().startswith(b"["):
            data = stream.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("input too large")
            value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
            if isinstance(value, dict):
                value = value.get("runs", [value])
            if not isinstance(value, list) or not 1 <= len(value) <= MAX_RUNS:
                raise ValueError(f"expected 1 to {MAX_RUNS} runs")
            yield from value
            return
        remaining = MAX_BYTES
        for index in range(MAX_RUNS + 1):
            line = stream.readline(remaining + 1)
            if not line:
                break
            remaining -= len(line)
            if remaining < 0 or index == MAX_RUNS:
                raise ValueError("input exceeds run or byte limit")
            if line.strip():
                yield json.loads(line.decode("utf-8"), object_pairs_hook=_unique)


def _identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or len(value) > 1024 or not value.isprintable() or not value.strip():
        raise ValueError(f"invalid {name}")
    return value


def _count(value: Any, name: str, low: int = 0, high: int = MAX_COUNT) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer in [{low}, {high}]")
    return value


def _outcome(row: Row) -> bool | None:
    if row.get("timed_out") or row.get("infra_error"):
        return None
    if row.get("status") in ("timeout", "timed_out", "infra_error", "unmeasured"):
        return None
    passed = row.get("passed", row.get("verified_pass"))
    if passed is not None and type(passed) is not bool:
        raise ValueError("passed must be boolean or null")
    if "reward" not in row:
        return passed
    reward = row["reward"]
    if reward is None:
        return None
    if type(reward) not in (int, float) or not 0 <= reward <= 1:
        raise ValueError("reward must be a number in [0, 1] or null")
    if "passed" in row and passed != (reward == 1):
        raise ValueError("conflicting reward and passed")
    return reward == 1


def _contribution(values: Any, agents: int) -> tuple[int, float]:
    if values is None:
        return 0, 0.0
    if not isinstance(values, (dict, list)) or len(values) > agents:
        raise ValueError("expected at most one contribution per agent in a list or map")
    if isinstance(values, dict):
        if not all(name.strip() for name in values):
            raise ValueError("empty contributor name")
        values = values.values()
    if not all(type(v) in (float, int) and 0 <= v <= MAX_COUNT for v in values):
        raise ValueError("invalid agent contributions")
    total = math.fsum(values)
    if not total:
        return 0, 0.0
    return sum(v > 0 for v in values), max(values) / total


def _parse(row: Row) -> _Run | None:
    if not isinstance(row, dict):
        raise ValueError("expected a run object")
    task = _identifier(row.get("task", row.get("task_id")), "task")
    passed = _outcome(row)
    if passed is None:
        return None
    agents = _count(row.get("agent_count", row.get("agents")), "agent_count", 1, 1024)
    contributors, share = _contribution(row.get("agent_contributions"), agents)
    flags = [row[key] for key in ("audit_flags", "flags") if key in row]
    clean = bool(flags) and all(f == [] or (type(f) is int and f == 0) for f in flags)
    verified = row.get("verified_pass", row.get("verified")) is True
    trajectory = row.get("trajectory_path")
    return _Run(
        task=task,
        run_id=_identifier(row.get("run_id", row.get("run_key", task)), "run_id"),
        agent_count=agents,
        passed=passed,
        output_tokens=_count(row.get("output_tokens", row.get("tokens_out")), "output_tokens"),
        inter_agent_tokens=_count(row.get("inter_agent_tokens"), "inter_agent_tokens"),
        inter_agent_messages=_count(row.get("inter_agent_messages"), "inter_agent_messages"),
        turns=_count(row["turns"], "turns") if row.get("turns") is not None else None,
        verified=verified and row.get("verified", True) is True,
        audit_clean=clean and row.get("chain_ok", True) is True,
        contributors=contributors,
        largest_share=share,
        trajectory_path=_identifier(trajectory, "trajectory_path") if trajectory is not None else None,
    )


def _load(path: Path) -> tuple[Arm, int]:
    groups: Arm = {}
    seen: set[tuple[str, str]] = set()
    unmeasured = 0
    size = None
    for index, row in enumerate(_records(path), 1):
        try:
            run = _parse(row)
            if run is None:
                unmeasured += 1
                continue
            if size is not None and run.agent_count != size:
                raise ValueError("agent count varies within the arm")
            size = run.agent_count
            key = (run.task, run.run_id)
            if key in seen:
                raise ValueError("repeated task requires distinct run IDs")
            seen.add(key)
            groups.setdefault(run.task, []).append(run)
        except ValueError as exc:
            raise ValueError(f"{path}, record {index}: {exc}") from exc
    assert len(seen) + unmeasured <= MAX_RUNS
    return groups, unmeasured


def _ratio(numerator: int | Fraction, denominator: int | Fraction) -> float | None:
    return float(numerator / denominator) if denominator else None


def _task_mean(by_repeats: Counter[int], task_count: int) -> Fraction:
    assert task_count > 0 and by_repeats
    return sum((Fraction(total, n) for n, total in by_repeats.items()), Fraction()) / task_count


def _matched_arm(arm: Arm, tasks: list[str]) -> tuple[Row, Fraction, Fraction]:
    passes_by_repeats: Counter[int] = Counter()
    output_by_repeats: Counter[int] = Counter()
    run_count = inter_tokens = messages = 0
    for task in tasks:
        runs = arm[task]
        repeats = len(runs)
        assert 0 < repeats <= MAX_RUNS
        run_count += repeats
        task_passes = task_output = 0
        for run in runs:
            task_passes += run.passed
            task_output += run.output_tokens
            inter_tokens += run.inter_agent_tokens
            messages += run.inter_agent_messages
        passes_by_repeats[repeats] += task_passes
        output_by_repeats[repeats] += task_output

    passes = passes_by_repeats.total()
    pass_rate = _task_mean(passes_by_repeats, len(tasks))
    mean_output = _task_mean(output_by_repeats, len(tasks))
    assert 0 <= passes <= run_count <= MAX_RUNS and 0 <= pass_rate <= 1
    metrics = {
        "agent_count": arm[tasks[0]][0].agent_count,
        "run_count": run_count,
        "passes": passes,
        "pass_rate": float(pass_rate),
        "total_output_tokens": output_by_repeats.total(),
        "mean_output_tokens_per_task": float(mean_output),
        "total_inter_agent_tokens": inter_tokens,
        "total_inter_agent_messages": messages,
        "inter_agent_tokens_per_solved_task": _ratio(inter_tokens, passes),
        "inter_agent_messages_per_solved_task": _ratio(messages, passes),
    }
    return metrics, pass_rate, mean_output


def _compare(baseline: Arm, candidate: Arm, min_pass_ratio: float) -> Row:
    tasks = sorted(baseline.keys() & candidate.keys())
    if not tasks:
        raise ValueError("baseline and candidate have no shared measured tasks")
    base, base_rate, base_output = _matched_arm(baseline, tasks)
    cand, cand_rate, cand_output = _matched_arm(candidate, tasks)
    pass_ratio = cand_rate / base_rate if base_rate else None
    return {
        "baseline": base,
        "candidate": cand,
        "matched_tasks": tasks,
        "unmatched_tasks": {
            "baseline": sorted(baseline.keys() - candidate.keys()),
            "candidate": sorted(candidate.keys() - baseline.keys()),
        },
        "pass_rate_delta": float(cand_rate - base_rate),
        "pass_ratio": None if pass_ratio is None else float(pass_ratio),
        "min_pass_ratio": min_pass_ratio,
        "parity_met": pass_ratio is not None and pass_ratio >= Fraction(str(min_pass_ratio)),
        "agent_compression_ratio": base["agent_count"] / cand["agent_count"],
        "output_token_reduction_ratio": _ratio(base_output - cand_output, base_output),
        "output_token_compression_ratio": _ratio(base_output, cand_output),
    }


def _select(arm: Arm, tasks: list[str], max_tokens: int, max_turns: int) -> list[Row]:
    eligible = [
        run for task in tasks for run in arm[task]
        if run.passed and run.verified and run.audit_clean
        and 0 < run.output_tokens <= max_tokens
        and run.turns is not None and 0 < run.turns <= max_turns
        and run.inter_agent_tokens > 0 and run.inter_agent_messages > 0
        and run.contributors >= 2 and run.largest_share <= MAX_SHARE
    ]
    eligible.sort(key=lambda r: (r.output_tokens, r.turns, r.largest_share, r.task, r.run_id))
    selected = []
    for rank, run in enumerate(eligible, 1):
        selected.append({
            "rank": rank, "task": run.task, "run_id": run.run_id,
            "trajectory_path": run.trajectory_path, "agent_count": run.agent_count,
            "verified_pass": True, "audit_flags": [], "output_tokens": run.output_tokens,
            "turns": run.turns, "inter_agent_tokens": run.inter_agent_tokens,
            "inter_agent_messages": run.inter_agent_messages, "contributors": run.contributors,
            "largest_contribution_share": run.largest_share,
        })
    return selected


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites swarm-distill-parity",
        description="Compare two fixed-size swarms on shared measured tasks and rank candidate passes.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Use one JSON object per line, a JSON array, or a .json file with a runs array.\n"
            "Each record: task, agent_count, passed (boolean), output_tokens, inter_agent_tokens,\n"
            "inter_agent_messages. Supply distinct run_id values for repeated tasks (default: task).\n"
            "Also accepts task_id, agents, reward (1 passes), tokens_out, run_key and flags.\n"
            "Null outcomes, timeouts and infrastructure errors are unmeasured. Tasks are weighted\n"
            "equally for pass rate and output. Communication includes failed attempts per pass.\n"
            "Selection requires verified=true with a pass, or verified_pass=true; audit_flags=[]\n"
            "or 0; positive turns, output and communication; and agent_contributions (list or\n"
            "map of nonnegative work amounts) with at least two contributors and none over 90%.\n"
            "Optional trajectory_path is copied, not opened. Rank by fewer output tokens, fewer\n"
            "turns, lower largest share, then task and run ID. The report trusts recorded evidence.\n"
            "Selection on matched tasks is independent of the pass-ratio threshold.\n"
            "Exit 0: pass ratio met. Exit 1: below threshold. Exit 2: invalid or undefined ratio."
        ),
    )
    parser.add_argument("--baseline", type=Path, required=True, help="N-agent run records")
    parser.add_argument("--candidate", type=Path, required=True, help="K-agent run records")
    parser.add_argument("--min-pass-ratio", type=rate_arg, default=1.0,
                        help="minimum candidate/baseline pass rate in [0,1] (default: 1)")
    parser.add_argument("--max-output-tokens", "--max-tokens", type=bounded_int(1, MAX_COUNT),
                        default=32_768, help="inclusive output limit for selection (default: 32768)")
    parser.add_argument("--max-turns", type=bounded_int(1, MAX_COUNT), default=128,
                        help="inclusive turn limit for selection (default: 128)")
    parser.add_argument("--out-manifest", type=Path, help="new JSONL file for ranked candidate passes")
    parser.add_argument("--json", action="store_true", help="print the report as canonical JSON")
    return parser


def _number(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.6g}"


def _display(report: Row) -> str:
    status = "met" if report["parity_met"] else "below threshold"
    if report["pass_ratio"] is None:
        status = "unavailable (no baseline passes)"
    lines = [
        f"{len(report['matched_tasks'])} matched tasks. Pass-rate parity: {status}.",
        f"Pass-rate delta (candidate - baseline): {report['pass_rate_delta']:+.6g}; "
        f"ratio: {_number(report['pass_ratio'])} (minimum {report['min_pass_ratio']}).",
        f"Agent compression: {report['agent_compression_ratio']:.6g}x; "
        f"output token reduction (fraction saved): {_number(report['output_token_reduction_ratio'])}.",
    ]
    for name in ("baseline", "candidate"):
        arm = report[name]
        lines.append(
            f"{name}: {arm['agent_count']} agents, pass rate {arm['pass_rate']:.2%}, "
            f"{arm['mean_output_tokens_per_task']:.6g} output tokens/task; per solve: "
            f"{_number(arm['inter_agent_tokens_per_solved_task'])} inter-agent tokens, "
            f"{_number(arm['inter_agent_messages_per_solved_task'])} messages. "
            f"Excluded: {arm['unmeasured_runs']} unmeasured runs, "
            f"{len(report['unmatched_tasks'][name])} unmatched tasks."
        )
    lines.append(f"Selected {len(report['selected'])} candidate trajectories:")
    for row in report["selected"]:
        lines.append(f"{row['rank']}. {row['task']} / {row['run_id']}: "
                     f"{row['output_tokens']} tokens, {row['turns']} turns")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        baseline, base_unknown = _load(args.baseline)
        candidate, cand_unknown = _load(args.candidate)
        report = _compare(baseline, candidate, args.min_pass_ratio)
        report["baseline"]["unmeasured_runs"] = base_unknown
        report["candidate"]["unmeasured_runs"] = cand_unknown
        report["selection_limits"] = {
            "max_output_tokens": args.max_output_tokens,
            "max_turns": args.max_turns,
            "max_contribution_share": MAX_SHARE,
        }
        report["selected"] = _select(
            candidate, report["matched_tasks"], args.max_output_tokens, args.max_turns,
        )
        if args.out_manifest is not None:
            args.out_manifest.parent.mkdir(parents=True, exist_ok=True)
            with args.out_manifest.open("x", encoding="utf-8") as handle:
                for row in report["selected"]:
                    handle.write(canon(row) + "\n")
        print(canon(report) if args.json else _display(report))
    except (OSError, ValueError, RecursionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if report["pass_ratio"] is None:
        return 2
    return 0 if report["parity_met"] else 1


def _dst_row(task: str, agents: int, **overrides: Any) -> Row:
    return {
        "task": task, "run_id": f"{agents}-{task}", "agent_count": agents,
        "passed": task != "failed", "verified": True, "audit_flags": [],
        "output_tokens": agents * 16, "turns": 6,
        "inter_agent_tokens": agents * 5, "inter_agent_messages": agents,
        "agent_contributions": [1] * agents,
    } | overrides


def _dst_compression(root: Path) -> None:
    cases: dict[str, Row] = {
        "z-fast": {}, "a-fast": {"trajectory_path": "fast.jsonl"}, "a-slow": {"turns": 10},
        "boundary": {"output_tokens": 100},
        "carry": {"agent_contributions": [20, 0, 0, 0]},
        "nominal-helper": {"agent_contributions": {"leader": 99, "helper": 1}},
        "flagged": {"audit_flags": ["integrity"]}, "unverified": {"verified": False},
        "over-tokens": {"output_tokens": 101}, "over-turns": {"turns": 11},
        "no-messages": {"inter_agent_messages": 0}, "no-tokens": {"inter_agent_tokens": 0},
        "failed": {},
    }
    candidate = [_dst_row(task, 4, **delta) for task, delta in cases.items()]
    baseline = [_dst_row(r["task"], 16, output_tokens=4 * r["output_tokens"]) for r in candidate]
    candidate.append(_dst_row("candidate-only", 4))
    baseline.append(_dst_row("baseline-only", 16, passed=False))
    left, right, manifest = root / "baseline.jsonl", root / "candidate.jsonl", root / "ranked.jsonl"
    rng = random.Random(20261222)
    for path, rows in ((left, baseline), (right, candidate)):
        rng.shuffle(rows)
        path.write_text("".join(canon(row) + "\n" for row in rows), encoding="utf-8")
    args = ["--baseline", str(left), "--candidate", str(right), "--json",
            "--max-output-tokens", "100", "--max-turns", "10"]
    code, output, errors = capture(lambda: main([*args, "--out-manifest", str(manifest)]))
    assert code == 0 and not errors, errors
    report = json.loads(output)
    count, solved = len(cases), len(cases) - 1
    assert report["matched_tasks"] == sorted(cases)
    for arm, messages in (("baseline", 16 * count), ("candidate", 4 * (count - 1))):
        stats = report[arm]
        assert stats["pass_rate"] == solved / count
        assert stats["inter_agent_tokens_per_solved_task"] == messages * 5 / solved
        assert stats["inter_agent_messages_per_solved_task"] == messages / solved
    assert report["parity_met"] and report["pass_rate_delta"] == 0 and report["pass_ratio"] == 1
    assert report["agent_compression_ratio"] == 4 and report["output_token_reduction_ratio"] == 0.75
    selected = report["selected"]
    expected = ("a-fast", "z-fast", "a-slow", "boundary")
    assert [(r["rank"], r["task"], r["run_id"]) for r in selected] == [
        (rank, task, f"4-{task}") for rank, task in enumerate(expected, 1)
    ]
    assert selected[0]["trajectory_path"] == "fast.jsonl"
    assert [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()] == selected

    next(row for row in candidate if row["task"] == "flagged")["passed"] = False
    right.write_text("".join(canon(row) + "\n" for row in reversed(candidate)), encoding="utf-8")
    code, output, errors = capture(lambda: main([*args, "--min-pass-ratio", "0.95"]))
    assert code == 1 and not errors, errors
    regression = json.loads(output)
    assert not regression["parity_met"] and regression["pass_rate_delta"] == -1 / count
    assert regression["pass_ratio"] == (solved - 1) / solved and regression["selected"] == selected


def _dst_repeats(root: Path) -> None:
    left, right = root / "left.json", root / "right.json"
    baseline = [_dst_row("one", 16), _dst_row("two", 16)]
    candidate = [_dst_row("one", 4), _dst_row("one", 4, run_id="retry", passed=False),
                 _dst_row("two", 4, output_tokens=128), {"task": "two", "reward": None}]
    del candidate[0]["audit_flags"]
    left.write_text(canon(baseline), encoding="utf-8")
    right.write_text(canon({"runs": candidate}), encoding="utf-8")
    args = ["--baseline", str(left), "--candidate", str(right), "--min-pass-ratio", "0.75", "--json"]
    code, output, errors = capture(lambda: main(args))
    assert code == 0 and not errors, errors
    report = json.loads(output)
    assert report["pass_ratio"] == 0.75 and report["candidate"]["unmeasured_runs"] == 1
    assert report["candidate"]["mean_output_tokens_per_task"] == 96
    assert [r["task"] for r in report["selected"]] == ["two"]
    right.write_text(canon([_dst_row("two", 4, passed=False)]), encoding="utf-8")
    code, output, errors = capture(lambda: main(args))
    assert code == 1 and not errors, errors
    report = json.loads(output)
    assert report["candidate"]["inter_agent_tokens_per_solved_task"] is None
    assert report["candidate"]["inter_agent_messages_per_solved_task"] is None
    assert report["selected"] == []
    right.write_text(canon([_dst_row("unknown", 4)]), encoding="utf-8")
    code, output, errors = capture(lambda: main(args))
    assert code == 2 and not output and "no shared measured tasks" in errors


def run_dst(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as work:
        _dst_compression(Path(work))
        _dst_repeats(Path(work))


if __name__ == "__main__":
    raise SystemExit(main())
