from __future__ import annotations

from pathlib import Path
from random import Random

from worldwatch._sim_cases import SimRun
from worldwatch._sim_harbor_cli import exercise_s11_cli_compat_github
from worldwatch._sim_harbor_diff import exercise_s11_diff_and_pace
from worldwatch._sim_harbor_preflight import exercise_s11_preflight_strict
from worldwatch._sim_harbor_view import exercise_s11_audit_html_csp, exercise_s11_storyboard_view


def exercise_harbor_audit_suite(run: SimRun, root: Path, rng: Random) -> None:
    _ = rng
    exercises = (
        ("cli-compat-github", exercise_s11_cli_compat_github),
        ("diff-and-pace", exercise_s11_diff_and_pace),
        ("storyboard-view", exercise_s11_storyboard_view),
        ("audit-html-csp", exercise_s11_audit_html_csp),
        ("preflight-strict", exercise_s11_preflight_strict),
    )
    for name, exercise in exercises:
        exercise(run, root / name, Random(f"{run.seed}:s11:{name}"))
