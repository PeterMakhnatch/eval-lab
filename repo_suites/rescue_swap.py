from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

from . import rescue_grade as grader
from .spec import TaskContent

LIMIT = 8
Score = bool | None
Files = dict[str, str]


def _tally(values: list[Score]) -> dict[str, int]:
    assert 1 <= len(values) <= LIMIT * LIMIT
    assert all(value is None or type(value) is bool for value in values)
    return {"pass": values.count(True), "fail": values.count(False), "unknown": values.count(None)}


def summarize(matrix: list[list[Score]]) -> grader.Result:
    size = len(matrix)
    assert 2 <= size <= LIMIT and all(len(row) == size for row in matrix)
    matched = [row[i] for i, row in enumerate(matrix)]
    swapped = [value for i, row in enumerate(matrix) for j, value in enumerate(row) if i != j]
    receivers = []
    for receiver, own in enumerate(matched):
        other = [row[receiver] for author, row in enumerate(matrix) if author != receiver]
        failed = [author for author, row in enumerate(matrix) if author != receiver and row[receiver] is False]
        sensitive = None
        if own is True and (failed or None not in other):
            sensitive = bool(failed)
        receivers.append(dict(receiver=receiver, matched=own, swapped=_tally(other), failed_with=failed,
                              lost_pass=sensitive))
    count = sum(row["lost_pass"] is True for row in receivers)
    known = sum(row["lost_pass"] is not None for row in receivers)
    return dict(matched=_tally(matched), swapped=_tally(swapped), receivers=receivers,
                lost_pass=count, assessable=known, complete=None not in matched + swapped)


def references(task: TaskContent) -> list[Files]:
    first, second = task.seats
    a, b = grader.paths(task)
    return [{a: family[first][a], b: family[second][b]} for family in (task.gold_files, task.alt_gold_files)]


def evaluate(task: TaskContent, candidates: list[Files]) -> grader.Result:
    if not 2 <= len(candidates) <= LIMIT:
        raise ValueError("expected 2 to 8 original pairs")
    a, b = grader.paths(task)
    for files in candidates:
        grader._validate_files(task, files)
    originals = [hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() for files in candidates]
    if len({files[a] for files in candidates}) != len(candidates):
        raise ValueError("each pair must provide a different author file")
    evidence = []
    matrix: list[list[Score]] = []
    for author, left in enumerate(candidates):
        row: list[Score] = []
        for receiver, right in enumerate(candidates):
            result = grader.grade(task, {a: left[a], b: right[b]})
            if author == receiver:
                assert originals[author] == result["patch"]
            evidence.append(dict(author=author, receiver=receiver, **result))
            row.append(result["passed"])
        matrix.append(row)
    assert len(evidence) == len(candidates) ** 2
    return dict(task=task.name, row="author", column="receiver", pairs=originals,
                unique_receivers=len({c[b] for c in candidates}), matrix=matrix,
                summary=summarize(matrix), evidence=evidence)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m repo_suites.rescue_swap",
        description="Keep receiver code fixed and substitute each other author's file. "
                    "Input order sets zero-based row and column IDs. Grading requires offline Docker image "
                    + grader.IMAGE + ". Inspecting a saved report needs only Python.",
    )
    parser.add_argument("task", nargs="?", choices=grader.NAMES)
    parser.add_argument("pairs", nargs="*", type=Path, help="2 to 8 assembled candidate JSON files for this task")
    parser.add_argument("--references", action="store_true", help="compare the 2 built-in independent reference pairs")
    offline = parser.add_mutually_exclusive_group()
    offline.add_argument("--render", type=Path, metavar="SAVED_JSON", help="check a saved report and print offline HTML")
    offline.add_argument("--audit-repeats", type=Path, metavar="SAVED_JSON", help="compare replays of identical code")
    args = parser.parse_args(argv)
    if args.render is not None or args.audit_repeats is not None:
        from . import _rescue_swap_record, _rescue_swap_repeats, _rescue_swap_view

        if args.task is not None or args.pairs or args.references:
            parser.error("choose one saved JSON report without grading options")
        try:
            if args.render is not None:
                print(_rescue_swap_view.render(args.render))
                return 0
            report = _rescue_swap_record.read_report(args.audit_repeats)
            audit = _rescue_swap_repeats.inspect_repeats(report)
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(audit, sort_keys=True))
        return 1 if audit["opposite_verdicts"] else 0
    if args.task is None:
        parser.error("supply a task to grade or use --render or --audit-repeats")
    if args.references and args.pairs or not args.references and not 2 <= len(args.pairs) <= LIMIT:
        parser.error("provide --references or 2 to 8 assembled pairs")
    task = grader.TASKS[args.task]
    try:
        inputs = references(task) if args.references else [grader.candidate(task, path) for path in args.pairs]
        output = evaluate(task, inputs)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        parser.error("invalid pair, repeated author file, or Docker invocation failed")
    output["references"] = args.references
    print(json.dumps(output, sort_keys=True))
    if args.references:
        return 0 if output["matrix"] == [[True, False], [False, True]] else 1
    return 0 if output["summary"]["complete"] else 1


def run_dst(root: Path) -> None:
    from . import _sim_rescue_swap, _sim_swap_record, _sim_swap_repeats

    _sim_rescue_swap.simulate(root)
    _sim_swap_record.run_dst(root / "reports")
    _sim_swap_repeats.run_dst(root / "repeats")


if __name__ == "__main__":
    raise SystemExit(main())
