from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def format_leaderboard_md(board: Mapping[str, Any]) -> str:
    cols = ("solo", "team", "silent", "review-loop")
    lines = ["| Task | " + " | ".join(cols) + " |", "|---|" + "|".join("---" for _ in cols) + "|"]
    for task, by_mode in sorted(board.get("tasks", {}).items()):
        cells = [
            f"{m['passed']}/{m['runs']} ({m['avg_wall']:.1f}s)" if (m := by_mode.get(col)) else "-"
            for col in cols
        ]
        lines.append(f"| `{task}` | " + " | ".join(cells) + " |")
    modes = board.get("modes", {})
    summary = ", ".join(
        f"`{col}` {m['passed']}/{m['runs']} ({round(100 * m['pass_rate'], 1)}%)"
        for col in cols
        if (m := modes.get(col))
    )
    if summary:
        lines.append("")
        lines.append(f"Totals ({board.get('passed', 0)}/{board.get('run_count', 0)} passed): {summary}.")
    return "\n".join(lines)


def format_reliability_md(rel: Mapping[str, Any]) -> str:
    lines = ["| Mode | Passed | Pass Rate | pass@2 | 95% Wilson CI |", "|---|---|---|---|---|"]
    for mode, row in sorted(rel.get("modes", {}).items()):
        lines.append(
            f"| `{mode}` | {row['passed']}/{row['runs']} | {100.0 * row['pass_rate']:.1f}% | "
            f"{100.0 * row['pass_at_2']:.1f}% | [{100.0 * row['ci_low']:.1f}%, {100.0 * row['ci_high']:.1f}%] |"
        )
    ov = rel.get("overall", {})
    if ov:
        lines.append("")
        lines.append(
            f"Overall ({ov.get('passed', 0)}/{ov.get('runs', 0)}): {100.0 * ov.get('pass_rate', 0.0):.1f}% "
            f"(pass@2 {100.0 * ov.get('pass_at_2', 0.0):.1f}%, 95% CI [{100.0 * ov.get('ci_low', 0.0):.1f}%, {100.0 * ov.get('ci_high', 0.0):.1f}%])."
        )
    return "\n".join(lines)


def format_models_md(summary: Mapping[str, Any]) -> str:
    lines = ["| Model | Passed | Pass Rate | pass@2 | 95% Wilson CI | Tok/Pass |", "|---|---|---|---|---|---|"]
    for model, row in sorted(summary.get("models", {}).items()):
        lines.append(
            f"| `{model}` | {row['passed']}/{row['runs']} | {100.0 * row['pass_rate']:.1f}% | "
            f"{100.0 * row['pass_at_2']:.1f}% | [{100.0 * row['ci_low']:.1f}%, {100.0 * row['ci_high']:.1f}%] | "
            f"{int(row.get('tokens_per_pass', 0)):,} |"
        )
    return "\n".join(lines)
