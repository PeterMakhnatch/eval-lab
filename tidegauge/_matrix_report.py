from __future__ import annotations

import json
import sys
from dataclasses import asdict
from fractions import Fraction
from typing import Any

from tidegauge.variance import Matrix, decompose_variance, summarize_reliability

_MAX_BYTES = 16 * 1024 * 1024
_MAX_GROUPS = 32


def _report(matrix: Matrix, threshold: float) -> dict[str, Any] | None:
    summary = summarize_reliability(matrix, (1, 2), threshold=threshold)
    first, second = summary.rows
    if second.attempted_tasks == 0:
        return None
    result = asdict(summary)
    if first.eligible_tasks >= 2 and second.eligible_tasks:
        result["variance"] = asdict(decompose_variance(matrix))
    return result


def _fraction(value: object) -> float:
    if not isinstance(value, Fraction):
        raise TypeError("not a rational estimate")
    return float(value)


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("attempt matrices exceed byte limit")
        request = json.loads(raw)
        if not isinstance(request, dict) or request.keys() != {"groups", "threshold"}:
            raise ValueError("expected attempt matrices and a pass threshold")
        groups = request["groups"]
        if not isinstance(groups, dict) or not 1 <= len(groups) <= _MAX_GROUPS:
            raise ValueError("expected bounded attempt matrices")
        reports = {arm: report for arm, matrix in groups.items() if (report := _report(matrix, request["threshold"])) is not None}
        print(json.dumps(reports, allow_nan=False, default=_fraction, separators=(",", ":"), sort_keys=True))
    except (ValueError, RecursionError) as exc:
        print(str(exc)[:256], file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
