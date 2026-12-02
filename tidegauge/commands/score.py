from __future__ import annotations

import argparse

from tidegauge import render, stats
from tidegauge.audit import audit_arm
from tidegauge.commands._common import (
    NAME_WIDTH,
    add_arms,
    add_common,
    add_reliability,
    counting_text,
    findings_text,
    load,
    other,
    pass_rule,
    pass_text,
    scope_text,
    value_format,
)
from tidegauge.model import Arm, Counting
from tidegauge.reliability import arm_reliability

DESCRIPTION = """``tidegauge score``: the score of each arm with both of its error bars."""
HELP = "score each arm, with rerun and task error bars"


def configure(parser: argparse.ArgumentParser) -> None:
    add_arms(parser)
    add_common(parser)
    add_reliability(parser)


def arm_report(arm: Arm, metric: str, counting: Counting, level: float) -> dict:
    outcomes = arm.outcomes(metric, counting)
    report: dict = {"name": arm.name, "tasks": 0, "trials": 0, "score": None}
    if not outcomes:
        return report
    s = stats.score(outcomes)
    rerun, tasks = s.ci_rerun(level), s.ci_tasks(level)
    report.update(
        tasks=s.n_tasks,
        trials=s.n_trials,
        attempts=[s.attempts_min, s.attempts_max],
        score=s.mean,
        mean_over_trials=s.micro,
        se_rerun=s.se_rerun,
        ci_rerun=[rerun.low, rerun.high] if rerun else None,
        se_tasks=s.se_tasks,
        ci_tasks=[tasks.low, tasks.high] if tasks else None,
        noise_floor=s.noise_floor(level),
        mixed_tasks=s.mixed_tasks,
        not_valid=sum(1 for t in arm.trials if not t.valid),
    )
    if metric == "reward":
        alt = arm.outcomes(metric, other(counting))
        report["score_other_counting"] = stats.score(alt).mean if alt else None
    return report


def build(arms: list[Arm], metric: str, counting: Counting, level: float) -> dict:
    findings = [f for arm in arms for f in audit_arm(arm)]
    return {
        "command": "score",
        "metric": metric,
        "trials": str(counting),
        "level": level,
        "arms": [arm_report(arm, metric, counting, level) for arm in arms],
        "findings": [f.as_dict() for f in findings],
    }


def _half(interval: list[float] | None) -> float | None:
    return None if interval is None else (interval[1] - interval[0]) / 2.0


def text(report: dict) -> str:
    value, _, unit = value_format(report["metric"])

    def spread(v: float | None) -> str:
        if v is None:
            return "n/a"
        return f"±{100 * v:.1f}" if unit else f"±{v:,.2f}"

    rows = []
    for a in report["arms"]:
        name = render.shorten(a["name"], NAME_WIDTH)
        if a["score"] is None:
            rows.append([name, 0, 0, "n/a", "n/a", "n/a", "n/a", ""])
            continue
        uneven = a["attempts"][0] != a["attempts"][1]
        rows.append(
            [
                name,
                a["tasks"],
                f"{a['trials']}*" if uneven else a["trials"],
                value(a["score"]),
                spread(_half(a["ci_rerun"])),
                spread(_half(a["ci_tasks"])),
                spread(a["noise_floor"]).lstrip("±"),
                a["not_valid"] or "",
            ]
        )
    out = [
        f"metric: {report['metric']} · {scope_text(report['metric'], report['trials'])} · "
        f"{100 * report['level']:.0f}% intervals",
        "",
        render.table(
            ["arm", "tasks", "trials", "score", "rerun", "tasks", "noise floor", "not valid"],
            rows,
            right=(1, 2, 3, 4, 5, 6, 7),
        ),
        "",
        "rerun        how far the score moves when the same tasks run again",
        "tasks        how far the score moves on a new sample of similar tasks",
        "noise floor  2 identical runs differ by less than this, 19 times in 20",
    ]
    if any(str(row[2]).endswith("*") for row in rows):
        out.append("*            tasks have different numbers of trials; each task has equal weight")
    moved = [
        a
        for a in report["arms"]
        if a.get("score_other_counting") is not None and abs(a["score_other_counting"] - a["score"]) >= 0.005
    ]
    if moved:
        out += ["", f"With the other counting rule ({counting_text(other(Counting(report['trials'])))}):"]
        out += [f"  {a['name']}: {value(a['score'])} -> {value(a['score_other_counting'])}" for a in moved]
    listing = findings_text(report["findings"])
    if listing:
        out += ["", "audit:", listing]
    if "reliability" in report:
        out += ["", *reliability_text(report["reliability"])]
    return "\n".join(out)


def _reliability_rows(label: str, row: dict) -> list[list]:
    return [
        ["" if index else label, k, tasks, render.pct(row["pass_at_k"][k]), render.pct(row["pass_pow_k"][k])]
        for index, (k, tasks) in enumerate(row["eligible_tasks"].items())
    ]


def reliability_text(arms: list[dict]) -> list[str]:
    assert arms
    by_k, stability, seated = [], [], []
    for a in arms:
        name = render.shorten(a["name"], NAME_WIDTH)
        counts = a["stability"]
        by_k += _reliability_rows(name, a)
        stability.append(
            [name, a["total_tasks"], counts["always_pass"], counts["flaky"], counts["always_fail"], counts["insufficient"]]
        )
        rosters = a["by_roster"]
        if len(rosters) > 1 or (rosters and rosters[0]["trials"] != a["trials"]):
            for roster in rosters:
                seated += _reliability_rows(f"{name} · {','.join(roster['roster'])}", roster)
    out = [
        pass_text(arms[0]["threshold"]),
        "",
        render.table(["arm", "k", "eligible", "pass@k", "pass^k"], by_k, right=(1, 2, 3, 4)),
        "",
        render.table(
            ["arm", "tasks", "always pass", "flaky", "always fail", "1 trial"], stability, right=(1, 2, 3, 4, 5)
        ),
    ]
    if seated:
        out += ["", render.table(["arm · seats", "k", "eligible", "pass@k", "pass^k"], seated, right=(1, 2, 3, 4))]
    rejected = sum(a["rejected_values"] for a in arms)
    if rejected:
        out += ["", f"{render.count(rejected, 'reward')} that are not finite numbers do not count as a pass"]
    return [
        *out,
        "",
        "pass@k    chance that at least 1 of k trials of a task passes",
        "pass^k    chance that all k trials of a task pass",
        "eligible  tasks with k or more counted trials; only these tasks are in the row",
        "flaky     tasks with 2 or more counted trials where some pass and some fail",
    ]


def run(args: argparse.Namespace) -> int:
    passes = pass_rule(args)
    arms = load(args)
    report = build(arms, args.metric, args.counting, args.level)
    if passes is not None:
        ks, threshold = passes
        report["reliability"] = [arm_reliability(arm, ks, args.counting, threshold) for arm in arms]
    print(render.to_json(report) if args.json else text(report))
    return 0
