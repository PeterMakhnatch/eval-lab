from __future__ import annotations

from . import rescue_grade as grader


def inspect_repeats(report: grader.Result) -> grader.Result:
    from .rescue_swap import LIMIT

    cells = report["evidence"]
    assert 2 <= len(report["pairs"]) <= LIMIT and len(cells) == len(report["pairs"]) ** 2
    seen: dict[str, grader.Result] = {}
    for cell in sorted(cells, key=lambda row: (row["author"], row["receiver"])):
        digest = cell["patch"]
        if digest not in seen:
            seen[digest] = dict(patch=digest, passing=[], failing=[], unknown=[])
        outcome = {True: "passing", False: "failing", None: "unknown"}[cell["passed"]]
        seen[digest][outcome].append([cell["author"], cell["receiver"]])
    groups = [group for _, group in sorted(seen.items())
              if len(group["passing"]) + len(group["failing"]) + len(group["unknown"]) > 1]
    opposite = sum(bool(group["passing"]) and bool(group["failing"]) for group in groups)
    incomplete = sum(bool(group["unknown"]) for group in groups)
    assert max(opposite, incomplete) <= len(groups) <= len(seen) <= len(cells)
    return dict(replays=len(cells), distinct_patches=len(seen), repeated_patches=len(groups),
                opposite_verdicts=opposite, incomplete=incomplete, groups=groups)
