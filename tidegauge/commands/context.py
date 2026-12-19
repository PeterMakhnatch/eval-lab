from __future__ import annotations

import argparse
import math
import statistics
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from itertools import pairwise

from tidegauge import atif_v2, render
from tidegauge.atif import Call, Trajectory, read_trajectory
from tidegauge.audit import SEVERITIES, Finding
from tidegauge.commands._common import NAME_WIDTH, add_arms, add_task_key, findings_text, load
from tidegauge.load import _read_regular_json
from tidegauge.model import Arm, Trial

DESCRIPTION = """``tidegauge context``: where do the input tokens of an agent run go?

An agent loop sends its whole context again with every model call. This command
reads the ATIF v1 or consolidated ATIF v2 trajectory of each trial and splits
the prompt tokens of each call in 2 parts: new tokens (the growth over the call
before, ``fresh_tokens`` in the JSON report) and re-sent tokens (the rest).
Context management and prompt caching can reduce only the re-sent part.
The split uses token counts. It compares no text.

A seat trial has 1 trajectory per seat (``seats/<seat>/agent/trajectory.json``,
or ``agent/<seat>/trajectory.json`` for AgentSystem). Its numbers add up the calls
of its seats. Its peak is the largest prompt of 1 seat.
"""
HELP = "show where the input tokens go: model calls, peak context, re-sent and cached shares, cost per pass"

DROP_BELOW = 0.5
USAGE_TOLERANCE = 0.01

TWICE_SHARE = 0.9
TWICE_TOLERANCE = 0.02

HEADERS = "arm,trials,usable,calls,input,peak,re-sent,cached,drops,USD/trial,USD/pass,s/call"
LEGEND = (
    "usable   trials with distinct logs and per-call prompt counts. Price coverage can differ",
    "calls    model calls in the median trial",
    "input    prompt tokens of the median trial, added over its calls",
    "peak     largest prompt of 1 call, in the median trial",
    "re-sent  share of the input tokens that repeat the prompt of the call before. Only growth is new",
    "cached   share of the input tokens that the provider read from its cache",
    "drops    trials where a prompt is less than half of the prompt before: compaction, summary or reset",
    "USD/trial  median of priced trials. USD/pass requires prices on all trials",
    "s/call   median seconds from 1 call to the next",
    "Token counts are the numbers that the adapter of each agent reports. Adapters do not all count alike.",
)
SEATS_LEGEND = (
    "A trial with several seats adds up the calls of its seats. Its peak is the largest prompt of 1 seat."
)
NOT_COVERED = "The token figures do not cover them."


def configure(parser: argparse.ArgumentParser) -> None:
    add_arms(parser)
    parser.add_argument("--reward-key", help="name of the reward to use when a verifier writes several")
    add_task_key(parser)
    parser.add_argument("--json", action="store_true", help="print the report as JSON, with 1 row per trial")


def _sum_run_values(values: Sequence[int | float | None]) -> int | float | None:
    known = [value for value in values if value is not None]
    return sum(known) if known and len(known) == len(values) else None


def _merge_system_runs(found: Sequence[Trajectory | None]) -> Trajectory | None:
    runs = [run for run in found if run is not None]
    if not runs:
        return None
    if len(runs) == 1 and len(found) == 1:
        return runs[0]
    first = runs[0]
    return replace(
        first,
        problem=next((run.problem for run in runs if run.problem), None),
        n_steps=sum(run.n_steps for run in runs),
        calls=tuple(replace(call, stream=(f"{i}:{key[0]}", key[1])) for i, run in enumerate(runs)
                    for call in run.calls for key in (call.stream or ("", ""),)),
        identities=tuple(pair for run in runs for pair in run.identities),
        nested_ids=tuple(name for run in runs for name in run.nested_ids),
        document_digests=tuple(item for run in runs for item in run.document_digests),
        component_paths=tuple(path for run in runs for path in run.component_paths or (run.path,)),
        incomplete_metrics=len(found) != len(runs) or any(run.incomplete_metrics for run in runs),
        total_prompt_tokens=_sum_run_values([run.total_prompt_tokens for run in runs]),
        total_completion_tokens=_sum_run_values([run.total_completion_tokens for run in runs]),
        total_cached_tokens=_sum_run_values([run.total_cached_tokens for run in runs]),
        total_cost_usd=_sum_run_values([run.total_cost_usd if run else None for run in found]),
        continued=any(run.continued for run in runs),
        subagents=sum(run.subagents for run in runs),
        agent_steps=sum(run.agent_steps for run in runs),
        last_agent_at=max((run.last_agent_at for run in runs if run.last_agent_at), default=None),
        last_step_at=max((run.last_step_at for run in runs if run.last_step_at), default=None),
        marked_complete=any(run.marked_complete for run in runs),
    )


def _agent_system_trial(trial: Trial) -> list[Trajectory | None]:
    try:
        result = _read_regular_json(trial.path, "result.json")
    except (OSError, ValueError, RecursionError):
        result = {}
    system = result.get("system_result") if isinstance(result, Mapping) else None
    agents = system.get("agents") if isinstance(system, Mapping) else None
    agents = agents if isinstance(agents, Mapping) else {}
    found = []
    for seat in trial.seats:
        records = [
            (key, row)
            for key, row in sorted(agents.items())
            if isinstance(row, Mapping) and row.get("agent_id") == seat
        ]
        if not records:
            found.append(read_trajectory(trial.path, system_seat=seat))
            continue
        runs: dict[str, Trajectory | None] = {}
        for execution, record in records:
            relative = record.get("trajectory_path") or f"agent/{execution}/trajectory.json"
            if isinstance(relative, str) and relative not in runs:
                runs[relative] = read_trajectory(trial.path, system_path=relative)
        found.append(_merge_system_runs(list(runs.values())))
    return found


def read_trial(trial: Trial) -> list[Trajectory | None]:
    if trial.seats and not (trial.path / "seats").is_dir():
        return _agent_system_trial(trial)
    return [read_trajectory(trial.path / "seats" / seat) for seat in trial.seats] or [
        read_trajectory(trial.path)
    ]


def state(trajectory: Trajectory | None, export_status: str | None = None) -> str:
    if trajectory is None:
        return "missing"
    if trajectory.problem:
        return "unreadable"
    if trajectory.path.name == atif_v2.NATIVE:
        if export_status == "written_partial":
            return "partial-atif-export"
        if export_status == "invalid":
            return "invalid-atif-status"
    if trajectory.incomplete_metrics:
        return "incomplete-call-metrics"
    if any(c.stream is not None and c.llm_calls not in (None, 1) for c in trajectory.calls):
        return "aggregate-call-metrics"
    return "usable" if trajectory.calls else "no-call-metrics"


def _states(trial: Trial, found: Sequence[Trajectory | None]) -> list[str]:
    if not trial.native_atif_v2:
        return [state(run) for run in found]
    return [state(run, trial.native_atif_v2.get(seat)) for seat, run in zip(trial.seats, found, strict=True)]


def trial_state(trial: Trial, found: Sequence[Trajectory | None]) -> str:
    states = _states(trial, found)
    needed = [s for seat, s in zip(trial.seats, states, strict=False) if seat in trial.model_seats] or states
    for status in ("unreadable", "missing", "no-call-metrics"):
        if status in needed:
            return status
    identifiers = Counter(pair for run in found if run for pair in run.identities)
    paths = Counter(path for run in found if run for path in run.component_paths or (run.path,))
    overlap = any(session is not None and n > 1 for (session, _), n in identifiers.items())
    if overlap or any(count > 1 for count in paths.values()):
        return "overlapping-trajectories"
    nested = {name for run in found if run for name in run.nested_ids}
    digests = Counter(digest for run in found if run for digest in run.document_digests)
    if any(n > 1 for n in digests.values()) or atif_v2.ambiguous_ids(identifiers, nested):
        return "ambiguous-trajectories"
    for status in ("partial-atif-export", "invalid-atif-status", "incomplete-call-metrics", "aggregate-call-metrics"):
        if status in states:
            return status
    return "usable"


def usable_runs(found: Sequence[Trajectory | None]) -> list[Trajectory]:
    return [trajectory for trajectory in found if trajectory is not None and trajectory.calls]


def passed(trial: Trial) -> bool:
    return bool(trial.valid and trial.reward and trial.reward > 0)


def _ratio(part: float | None, whole: float) -> float | None:
    return None if part is None or not whole else part / whole


def _median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None


def p90(values: Sequence[float]) -> float | None:
    if len(values) < 2:
        return float(values[0]) if values else None
    return statistics.quantiles(values, n=10, method="inclusive")[-1]


def _whole(parts: Sequence[float | None]) -> float | None:
    if not parts or None in parts:
        return None
    total = sum(part for part in parts if part is not None)
    return total if math.isfinite(total) else None


def cost_of(trial: Trial, runs: Sequence[Trajectory]) -> float | None:
    costs = []
    for run in runs:
        cost = run.total_cost_usd
        if cost is None and not run.incomplete_metrics:
            cost = _whole([call.cost_usd for call in run.calls])
        costs.append(cost)
    total = _whole(costs)
    return total if total is not None else trial.cost_usd


def _streams(run: Trajectory) -> list[list[Call]]:
    streams: dict[tuple[str, str] | None, list[Call]] = {}
    for call in run.calls:
        streams.setdefault(call.stream, []).append(call)
    return list(streams.values())


def trial_report(trial: Trial, found: Sequence[Trajectory | None]) -> dict:
    row: dict = {
        "trial": trial.trial_name,
        "task": trial.task,
        "passed": passed(trial),
        "trajectory": trial_state(trial, found),
    }
    if trial.seats:
        row["seats"] = dict(zip(trial.seats, _states(trial, found), strict=True))
    if trial.native_atif_v2:
        row["native_atif_v2"] = dict(trial.native_atif_v2)
    if row["trajectory"] in ("incomplete-call-metrics", "aggregate-call-metrics"):
        totals = [run for run in found if run is not None]
        row["cost_usd"] = _whole([run.total_cost_usd for run in totals])
        row["output_tokens"] = _whole([run.total_completion_tokens for run in totals])
    if row["trajectory"] != "usable":
        if trial.cost_usd is not None:
            row["recorded_cost_usd"] = trial.cost_usd
        return row
    runs = usable_runs(found)
    calls = [call for run in runs for call in run.calls]
    streams = [stream for run in runs for stream in _streams(run)]
    pairs = [pair for stream in streams for pair in pairwise(stream)]
    total = sum(call.prompt_tokens for call in calls)
    firsts = [stream[0].prompt_tokens for stream in streams]
    fresh = sum(firsts) + sum(max(0, b.prompt_tokens - a.prompt_tokens) for a, b in pairs)
    assert 0 <= fresh <= total
    reported = [call.cached_tokens for call in calls if call.cached_tokens is not None]
    cached = sum(reported) if len(reported) == len(calls) else None
    output = [run.total_completion_tokens if run.root_calls is not None else
              _whole([call.completion_tokens for call in run.calls]) for run in runs]
    gaps = [(b.timestamp - a.timestamp).total_seconds() for a, b in pairs if a.timestamp and b.timestamp]
    row.update(
        calls=len(calls),
        input_tokens=total,
        output_tokens=_whole(output),
        first_context=max(firsts),
        peak_context=max(call.prompt_tokens for call in calls),
        fresh_tokens=fresh,
        resent_share=_ratio(total - fresh, total),
        cached_tokens=cached,
        cached_share=_ratio(cached, total),
        context_drops=sum(1 for a, b in pairs if b.prompt_tokens < DROP_BELOW * a.prompt_tokens),
        cost_usd=cost_of(trial, runs),
        seconds_per_call=_median(gaps),
    )
    return row


def arm_report(name: str, rows: list[dict]) -> dict:
    usable = [row for row in rows if row["trajectory"] == "usable"]
    total = sum(row["input_tokens"] for row in usable)
    resent = total - sum(row["fresh_tokens"] for row in usable)
    cached = [row["cached_tokens"] for row in usable if row["cached_tokens"] is not None]
    priced = [row for row in rows if row.get("cost_usd") is not None]
    passes = sum(1 for row in priced if row["passed"])
    seconds = [row["seconds_per_call"] for row in usable if row["seconds_per_call"] is not None]
    return {
        "name": name,
        "trials": len(rows),
        "usable": len(usable),
        "calls_median": _median([row["calls"] for row in usable]),
        "input_tokens_median": _median([row["input_tokens"] for row in usable]),
        "input_tokens_total": total if usable else None,
        "peak_context_median": _median([row["peak_context"] for row in usable]),
        "peak_context_p90": p90([row["peak_context"] for row in usable]),
        "resent_share": _ratio(resent, total),
        "cached_share": _ratio(sum(cached) if cached and len(cached) == len(usable) else None, total),
        "trials_with_drop": sum(1 for row in usable if row["context_drops"]) if usable else None,
        "trials_with_cost": len(priced),
        "cost_median": _median([row["cost_usd"] for row in priced]),
        "cost_per_pass": sum(row["cost_usd"] for row in priced) / passes if passes and len(rows) == len(priced) else None,
        "seconds_per_call_median": _median(seconds),
        "per_trial": rows,
    }


def check_trajectories(
    name: str, read: Sequence[tuple[Trial, Sequence[Trajectory | None]]]
) -> Iterator[Finding]:
    judged = [(trial, found, trial_state(trial, found)) for trial, found in read]
    yield from _coverage_findings(name, judged)
    usable = [(trial, usable_runs(found)) for trial, found, verdict in judged if verdict == "usable"]
    yield from _usage_findings(name, usable)
    yield from _cache_findings(name, usable)


def _coverage_findings(
    name: str, judged: Sequence[tuple[Trial, Sequence[Trajectory | None], str]]
) -> Iterator[Finding]:
    states = Counter(verdict for _, _, verdict in judged)
    if states["missing"]:
        seats = any(trial.seats for trial, _, verdict in judged if verdict == "missing")
        yield Finding(
            "trajectory-missing",
            "note",
            f"{states['missing']} of {len(judged)} trials have no agent trajectory"
            f"{' for 1 or more seats' if seats else ''}. {NOT_COVERED}",
            name,
            {"count": states["missing"]},
        )
    broken = [t for _, found, verdict in judged if verdict == "unreadable" for t in found if t and t.problem]
    if broken:
        reasons = Counter(trajectory.problem for trajectory in broken)
        shown = ", ".join(f"{reason} ×{count}" for reason, count in reasons.most_common(3))
        yield Finding(
            "trajectory-unreadable",
            "warn",
            f"{states['unreadable']} of {len(judged)} trials have a trajectory file that cannot be read as ATIF "
            f"({shown}). {NOT_COVERED}",
            name,
            {
                "count": states["unreadable"],
                "reasons": dict(reasons),
                "paths": [str(t.path) for t in broken[:10]],
            },
        )
    for code, reason in (
        ("ambiguous-trajectories", "repeat a document or share a nested trajectory ID without enough session IDs to separate calls"),
        ("overlapping-trajectories", "repeat a session and trajectory ID across logs, so calls may overlap"),
        ("partial-atif-export", "contain a partial ATIF v2 export. Child calls may be missing"),
        ("invalid-atif-status", "have an unrecognized ATIF v2 export status"),
        ("incomplete-call-metrics", "include a call without prompt tokens or an unavailable execution"),
        ("aggregate-call-metrics", "include a usage entry that does not represent exactly one call"),
    ):
        if states[code]:
            yield Finding(code, "warn", f"{states[code]} of {len(judged)} trials {reason}. {NOT_COVERED}",
                          name, {"count": states[code]})
    if states["no-call-metrics"]:
        yield Finding(
            "no-call-metrics",
            "note",
            f"{states['no-call-metrics']} of {len(judged)} trials have an ATIF trajectory in which no model call "
            f"reports prompt tokens. {NOT_COVERED}",
            name,
            {"count": states["no-call-metrics"]},
        )


def _usage_findings(name: str, usable: Sequence[tuple[Trial, list[Trajectory]]]) -> Iterator[Finding]:
    sums = [sum(call.prompt_tokens for run in runs for call in run.calls) for _, runs in usable]
    finals = [_whole([run.total_prompt_tokens for run in runs]) for _, runs in usable]
    totals = [(calls, final) for calls, final in zip(sums, finals, strict=True) if final]
    results = [
        (calls, trial.tokens_in) for calls, (trial, _) in zip(sums, usable, strict=True) if trial.tokens_in
    ]
    off = [
        sum(1 for calls, recorded in pairs if abs(calls - recorded) > USAGE_TOLERANCE * recorded)
        for pairs in (totals, results)
    ]
    held = [_ratio(sum(c for c, _ in pairs), sum(r for _, r in pairs)) for pairs in (totals, results)]
    if any(off):
        yield Finding(
            "usage-mismatch",
            "warn",
            f"In {off[0]} of {len(totals)} trials the prompt tokens of the calls differ by more than "
            f"{USAGE_TOLERANCE:.0%} from final_metrics in the trajectory. In {off[1]} of {len(results)} trials they "
            f"differ from the input tokens in result.json. The calls hold {render.pct(held[0])} and "
            f"{render.pct(held[1])} of those totals. The table uses the sums over the calls.",
            name,
            {
                "vs_final_metrics": off[0],
                "with_final_metrics": len(totals),
                "calls_share_of_final_metrics": held[0],
                "vs_result": off[1],
                "with_result": len(results),
                "calls_share_of_result": held[1],
            },
        )


def _cache_findings(name: str, usable: Sequence[tuple[Trial, list[Trajectory]]]) -> Iterator[Finding]:
    pairs = twice = 0
    for _, runs in usable:
        for run in runs:
            for a, b in (pair for stream in _streams(run) for pair in pairwise(stream)):
                before, after = a.cached_tokens, b.cached_tokens
                if not before or not after:
                    continue
                pairs += 1
                if abs(a.prompt_tokens - before - after) <= TWICE_TOLERANCE * after:
                    twice += 1
    assert 0 <= twice <= pairs
    if pairs and twice >= TWICE_SHARE * pairs:
        yield Finding(
            "cached-counted-twice",
            "warn",
            f"In {twice} of {pairs} call pairs, prompt tokens minus cached tokens equal the cached tokens of the "
            "next call. An adapter leaves this mark when it adds cached tokens to a prompt count that already holds "
            "them. The token figures of this arm can be about 2 times too high.",
            name,
            {"pairs": pairs, "matching": twice},
        )
    over = [
        sum(1 for run in runs for call in run.calls if (call.cached_tokens or 0) > call.prompt_tokens)
        for _, runs in usable
    ]
    if any(over):
        yield Finding(
            "cached-exceeds-input",
            "warn",
            f"{sum(over)} calls in {sum(1 for count in over if count)} trials report more cached tokens than prompt "
            "tokens. ATIF defines cached tokens as a part of prompt tokens. These calls break that rule, so the "
            "token figures of this arm are not reliable.",
            name,
            {"calls": sum(over), "trials": sum(1 for count in over if count)},
        )


def build(arms: list[Arm]) -> dict:
    reports, findings = [], []
    for arm in arms:
        read = [(trial, read_trial(trial)) for trial in arm.trials]
        report = arm_report(arm.name, [trial_report(trial, found) for trial, found in read])
        reports.append(report)
        if 0 < report["trials_with_cost"] < report["trials"]:
            findings.append(Finding("partial-cost", "warn", "Some trials lack complete pricing. Cost per pass is unknown.",
                                    arm.name, {"priced": report["trials_with_cost"], "trials": report["trials"]}))
        findings.extend(check_trajectories(arm.name, read))
    return {"command": "context", "arms": reports, "findings": [f.as_dict() for f in findings]}


def _tokens(value: float | None) -> str:
    if value is None:
        return "n/a"
    for unit, size in (("G", 1e9), ("M", 1e6), ("k", 1e3)):
        if value >= size:
            return f"{value / size:.1f}{unit}"
    return f"{value:.0f}"


def _usd(value: float | None) -> str:
    return "n/a" if value is None else f"${value:,.2f}"


def text(report: dict) -> str:
    rows = [
        [
            render.shorten(a["name"], NAME_WIDTH),
            a["trials"],
            a["usable"],
            render.number(a["calls_median"], 1),
            _tokens(a["input_tokens_median"]),
            _tokens(a["peak_context_median"]),
            render.pct(a["resent_share"]),
            render.pct(a["cached_share"]),
            "n/a" if a["trials_with_drop"] is None else a["trials_with_drop"],
            _usd(a["cost_median"]),
            _usd(a["cost_per_pass"]),
            render.number(a["seconds_per_call_median"], 1),
        ]
        for a in report["arms"]
    ]
    headers = HEADERS.split(",")
    out = [render.table(headers, rows, right=range(1, len(headers))), "", *LEGEND]
    if any("seats" in row for a in report["arms"] for row in a["per_trial"]):
        out.append(SEATS_LEGEND)
    listing = findings_text(report["findings"], severities=SEVERITIES)
    if listing:
        out += ["", "accounting:", listing]
    return "\n".join(out)


def run(args: argparse.Namespace) -> int:
    report = build(load(args))
    print(render.to_json(report) if args.json else text(report))
    return 0
