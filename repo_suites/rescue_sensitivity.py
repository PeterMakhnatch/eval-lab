from __future__ import annotations

import argparse
import json
import re
import subprocess
import tokenize
from collections.abc import Sequence
from io import StringIO
from pathlib import Path

from . import rescue_grade as grader
from . import rescue_swap
from .spec import TaskContent


def _described(source: str, name: str) -> str:
    assert name.isidentifier()
    bom = "\ufeff" if source.startswith("\ufeff") else ""
    return bom + f'"Works with {name}."\n' + source.removeprefix(bom)


def _case(task: TaskContent, files: dict[str, str], case: str, role: str | None,
          reference: grader.Result | None) -> grader.Result:
    result = grader.grade(task, files)
    checks = result["checks"]
    assert result["task"] == task.name and result["image"] == grader.IMAGE
    assert [item["check"] for item in checks] == [group.name for group in task.checks]
    changed = None
    if reference and reference["passed"] is not None and result["passed"] is not None:
        changed = [item["check"] for item, before in zip(checks, reference["checks"], strict=True)
                   if (item["status"], item["failed"]) != (before["status"], before["failed"])]
    return dict(case=case, role=role, patch_sha256=result["patch"], passed=result["passed"], checks=checks,
                compared_to=reference["case"] if reference else None, changed_checks=changed)


def evaluate(task: TaskContent, candidate: Path | None = None) -> grader.Result:
    files = grader.candidate(task, candidate) if candidate is not None else rescue_swap.references(task)[0]
    paths = grader.paths(task)
    pairs = []
    for role, path, other in zip(task.seats, paths, reversed(paths), strict=True):
        peer = Path(other).stem
        words = ("x" * len(peer), peer)
        neutral, named = (files | {path: _described(files[path], word)} for word in words)
        assert neutral != named and len(neutral[path]) == len(named[path])
        grader._validate_files(task, named)
        pairs.append((role, neutral, named))
    assert len(pairs) == 2
    baseline = _case(task, files, "original", None, None)
    cases = [baseline]
    status = "baseline_failed" if baseline["passed"] is False else "unknown"
    if baseline["passed"] is True:
        for role, neutral, named in pairs:
            control = _case(task, neutral, role + ".neutral", role, baseline)
            cases.extend((control, _case(task, named, role + ".peer", role, control)))
        if all(case["passed"] is not None for case in cases):
            if any(case["passed"] is False for case in cases if case["compared_to"] == "original"):
                status = "neutral_failed"
            else:
                status = "changed" if any(case["changed_checks"] for case in cases) else "stable"
    return dict(schema="rescue.sensitivity.v1", task=task.name, image=grader.IMAGE,
                source="gold" if candidate is None else "candidate", status=status, cases=cases)


class _InvalidDescription(ValueError):
    pass


def _masked(source: str, peer: str) -> tuple[str, int]:
    assert peer.isascii() and peer.isidentifier() and 0 < len(source) <= 20000
    start = int(source.startswith("\ufeff"))
    if "\x00" in source or "\r" in source.replace("\r\n", ""):
        raise _InvalidDescription
    for line in source[start:].split("\n"):
        text = line.lstrip(" \t")
        if text not in ("", "\r") and not text.startswith("#"):
            break
        if re.search("coding[:=]", text):
            raise _InvalidDescription
        start += len(line) + 1
    body = source[start:]
    if not body.startswith(("'", '"')):
        raise _InvalidDescription
    tokens = tokenize.generate_tokens(StringIO(body).readline)
    try:
        literal = next(tokens)
        end = next(tokens)
        if end.type == tokenize.COMMENT:
            end = next(tokens)
    except (StopIteration, SyntaxError, tokenize.TokenError, RecursionError) as error:
        raise _InvalidDescription from error
    if (literal.type != tokenize.STRING or "\\" in literal.string or not body.startswith(literal.string)
            or end.type != tokenize.NEWLINE or end.start[0] != literal.end[0]):
        raise _InvalidDescription
    masked, count = re.subn(rf"\b{peer}\b", "x" * len(peer), literal.string)
    if not count:
        raise _InvalidDescription
    result = source[:start] + masked + body[len(literal.string):]
    assert len(result.encode()) == len(source.encode()) and result != source
    return result, count


def mask_description(task: TaskContent, candidate: Path, role: str) -> grader.Result:
    if role not in task.seats:
        raise ValueError("unknown role")
    files = grader.candidate(task, candidate)
    paths = grader.paths(task)
    index = task.seats.index(role)
    path, peer = paths[index], Path(paths[1 - index]).stem
    masked, count = _masked(files[path], peer)
    original = _case(task, files, "original", None, None)
    variant = _case(task, files | {path: masked}, role + ".masked", role, original)
    outcomes = {(False, True): "failure_cleared", (False, False): "still_fails",
                (True, False): "new_failure", (True, True): "still_passes"}
    effect = outcomes.get((original["passed"], variant["passed"]), "unknown")
    status = "unknown"
    if variant["changed_checks"] is not None:
        status = "changed" if variant["changed_checks"] else "stable"
    return dict(schema="rescue.sensitivity.v1", task=task.name, image=grader.IMAGE, source="candidate",
                status=status, effect=effect, masked_occurrences=count, cases=[original, variant])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m repo_suites.rescue_sensitivity",
        description="Grade the original pair, then prepend a module description to one role at a time. "
                    "Compare a neutral placeholder with the other module's name at the same length. "
                    "Only the task checks determine changes. Code that uses its own description can behave differently. "
                    f"Offline Docker requires cached image {grader.IMAGE}. No downloads or model calls.",
        epilog="When adding descriptions, a failed baseline or neutral control exits 1. Masking compares both "
               "grades even if the original failed. Stable means unchanged checks, including unchanged failures. "
               "Unknown grades exit 1. Invalid inputs or invocation errors exit 2.")
    parser.add_argument("task", choices=grader.NAMES)
    parser.add_argument("--candidate", type=Path, action="append", help="assembled two-file Rescue JSON instead of "
                        "gold. Each source must fit the 20000-byte limit including any added description.")
    parser.add_argument("--mask-description", metavar="ROLE", action="append",
                        help="with --candidate, replace whole peer names in this role's leading module description "
                             "with equal-length x strings. Requires one plain unescaped string on its own.")
    parser.add_argument("--require-stable", action="store_true", help="also exit 1 when a peer name changes a check")
    args = parser.parse_args(argv)
    task = grader.TASKS[args.task]
    if args.candidate and len(args.candidate) != 1:
        parser.error("supply one candidate")
    if args.mask_description and (not args.candidate or len(args.mask_description) != 1
                                  or args.mask_description[0] not in task.seats):
        parser.error("--mask-description requires --candidate and one role from " + ", ".join(task.seats))
    try:
        if args.mask_description:
            report = mask_description(task, args.candidate[0], args.mask_description[0])
        else:
            report = evaluate(task, args.candidate[0] if args.candidate else None)
    except _InvalidDescription:
        parser.error("expected one plain leading module description containing the peer module name")
    except (ValueError, OSError, RecursionError, subprocess.SubprocessError):
        parser.error("invalid candidate, insufficient room for descriptions, or Docker invocation failed")
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] != "stable" and (args.require_stable or report["status"] != "changed"))


def run_dst(root: Path) -> None:
    from . import _sim_rescue_sensitivity

    _sim_rescue_sensitivity.simulate(root)


if __name__ == "__main__":
    raise SystemExit(main())
