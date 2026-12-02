from __future__ import annotations

import base64
import hashlib
import math
import os
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from campaign._scorecard_metrics import Usage, trial_metrics
from campaign._scorecard_reliability import (
    orient_reliability_deltas,
    reliability_section_html,
    summarize_agent_system_guard,
)
from seatcore.agent_system import detect_agent_system_trial
from seatcore.chain import canonical_json
from worldwatch._chain import (
    find_bespoke_board_log,
    find_cooperbench_event_log,
    find_olam_event_log,
    read_jsonl_static,
)
from worldwatch._compare_arms import _extract_pairing_key, _parse_arm_spec
from worldwatch._compare_triad import _classify_arm_role
from worldwatch._io import atomic_write_text, discover_trials
from worldwatch._trial import TrialBundle, load_trial_bundle
from worldwatch.compare import (
    _MAX_METRIC_ABS,
    _PASS_THRESHOLD,
    _ArmEval,
    _build_comparison,
    _summarize_arm,
    _TrialEntry,
)
from worldwatch.dashboard import esc as escape_html
from worldwatch.detectors import analyze_trial_detectors
from worldwatch.model import (
    DEFAULT_STALL_SECONDS,
    MAX_REPORT_JSON_NODES,
    MAX_TRIALS,
    InputError,
    as_list,
    as_map,
    finite_float,
    sanitize_surrogates,
)
from worldwatch.validity import classify_trial_validity

_MAX_ARMS = 64
_PASS_COMPARISONS = ("S0k_vs_S1", "Sk_vs_S1", "Sk_vs_S0k", "Sk_guard_vs_Sk")
_COORDINATION_DETECTORS = ("dup_unseen", "batch_blind_act")
_GUARD_EVENT_KEYS = (
    "unread_blocks", "claim_lock_rejections", "barrier_events", "barrier_rejections",
    "review_events", "review_rejections",
)

_CSS = """
:root{--bg:#0b0f17;--panel:#131a26;--border:#29384c;--text:#e2e8f0;--muted:#94a3b8;--accent:#38bdf8;--ok:#34d399;--bad:#fb7185}
*{box-sizing:border-box}body{margin:0;padding:24px;background:var(--bg);color:var(--text);font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace}h1{color:var(--accent);font-size:22px;margin:0}h2{font-size:15px;color:var(--muted);margin-top:26px}.meta{color:var(--muted)}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}.card,table{background:var(--panel);border:1px solid var(--border);border-radius:7px}.card{padding:14px}.label{color:var(--muted);font-size:11px;text-transform:uppercase}.value{font-size:19px;font-weight:700;margin-top:5px;overflow-wrap:anywhere}.verdict{border-left:4px solid var(--accent);margin:18px 0}.reasons{margin-bottom:0}.toolbar{margin:16px 0}input{width:min(440px,100%);padding:8px 11px;color:var(--text);background:var(--panel);border:1px solid var(--border);border-radius:5px;font:inherit}table{width:100%;border-collapse:collapse;overflow:hidden}th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--border);vertical-align:top}th{background:#0f1520;color:var(--muted)}tr:last-child td{border-bottom:0}.num{text-align:right;font-variant-numeric:tabular-nums}.ok{color:var(--ok)}.bad{color:var(--bad)}
""".strip()

_JS = """
(function(){var box=document.getElementById("scorecard-filter");if(!box)return;box.addEventListener("input",function(){var q=box.value.toLowerCase();var rows=document.querySelectorAll("tr[data-filter]");for(var i=0;i<rows.length;i++){var text=(rows[i].getAttribute("data-filter")||"").toLowerCase();rows[i].style.display=text.indexOf(q)!==-1?"":"none";}});})();
""".strip()
_JS_SHA256 = base64.b64encode(hashlib.sha256(_JS.encode("utf-8")).digest()).decode("ascii")
_CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; style-src 'unsafe-inline'; "
    f"script-src 'sha256-{_JS_SHA256}'; img-src data:;"
)


class ScorecardError(Exception):
    pass


def esc(value: Any) -> str:
    raw = "" if value is None else sanitize_surrogates(str(value))
    cleaned = "".join(char if char.isprintable() else f"\\u{ord(char):06x}" for char in raw)
    return escape_html(cleaned)


def _root_specs(root: Path) -> tuple[list[str], str]:
    if not root.exists() or not root.is_dir():
        raise ScorecardError(f"matrix root is not a directory: {root}")
    base = root / "output" if (root / "output").is_dir() else root
    entries: list[tuple[str, Path]] = []
    try:
        with os.scandir(base) as scan:
            for entry in scan:
                if entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."):
                    entries.append((entry.name, Path(entry.path)))
                    if len(entries) > _MAX_ARMS:
                        raise ScorecardError(f"at most {_MAX_ARMS} arms may be scored at once")
    except OSError as exc:
        raise ScorecardError(f"cannot discover arms under {base}: {exc}") from None
    entries.sort(key=lambda item: item[0])
    if len(entries) < 2:
        raise ScorecardError("at least two immediate child arm directories are required")
    return [f"{name}={path}" for name, path in entries], str(root)


@dataclass(slots=True)
class _Budget:
    token_sums: list[int] = field(default_factory=lambda: [0, 0, 0])
    token_counts: list[int] = field(default_factory=lambda: [0, 0, 0])
    turns: int = 0
    turn_trials: int = 0
    timed_turns: int = 0
    timed_trials: int = 0
    seconds: float = 0.0

    def observe(self, usage: Usage, turns: int | None, seconds: float | None) -> None:
        for i, value in enumerate(usage):
            if value is not None:
                self.token_sums[i] += value
                self.token_counts[i] += 1
        if turns is not None:
            self.turns += turns
            self.turn_trials += 1
            if seconds is not None:
                assert math.isfinite(seconds) and seconds > 0
                self.timed_turns += turns
                self.timed_trials += 1
                self.seconds += seconds

    def summary(self, entries: Sequence[_TrialEntry], arm: Mapping[str, Any]) -> dict[str, Any]:
        token_means = {
            key: round(total / count, 3) if count else None
            for key, total, count in zip(
                ("mean_input", "mean_output", "mean_total"), self.token_sums, self.token_counts, strict=True
            )
        }
        measured = [(e.reward, e.tokens) for e in entries if e.measured and e.reward is not None and e.tokens is not None]
        tokens = sum(count for _, count in measured)
        rewards = math.fsum(reward for reward, _ in measured)
        mean_tokens = tokens / len(measured) if measured else None
        successes = sum(1 for e in entries if e.measured and e.reward is not None and e.reward >= _PASS_THRESHOLD)
        pass_rate = successes / arm["measured"] if successes else None
        return {
            "tokens": token_means,
            "mean_tokens": token_means["mean_total"],
            "total_tokens": self.token_sums[2] if self.token_counts[2] else None,
            "mean_measured_tokens": round(mean_tokens, 3) if mean_tokens is not None else None,
            "tokens_per_success": round(mean_tokens / pass_rate, 3) if mean_tokens is not None and pass_rate else None,
            "mean_turns": round(self.turns / self.turn_trials, 6) if self.turn_trials else None,
            "turns_per_minute": round(60.0 * self.timed_turns / self.seconds, 6) if self.timed_trials else None,
            "reward_per_100k_tokens": round(100_000.0 * rewards / tokens, 6) if tokens > 0 else None,
            "efficiency_trials": {"turns": self.turn_trials, "timed_turns": self.timed_trials, "reward_and_tokens": len(measured)},
        }


def _system_record(
    bundle: TrialBundle, entry: _TrialEntry, usage: Usage, turns: int | None, seconds: float | None,
) -> dict[str, Any]:
    system = bundle.extra_meta["agent_system"]
    services = Counter(row["service"] for row in system["events"] if row["recognized"])
    return {
        "trial": bundle.trial_name, "task": bundle.task_name, "system": system["system_name"],
        "agent_count": len(bundle.seats), "recognized_events": services.total(), "services": dict(services),
        "turns": turns, "duration_seconds": seconds, "input_tokens": usage[0], "output_tokens": usage[1],
        "tokens": entry.tokens, "cost_usd": entry.cost_usd,
        "reward": entry.reward if entry.measured else None,
        "grades": [{k: grade[k] for k in ("step", "worker", "reward")} for grade in system["grades"]],
    }


def _trial_entry(bundle: TrialBundle, tokens: int | None, cost: float | None) -> _TrialEntry:
    path, ecosystem = bundle.path, bundle.ecosystem
    validity = classify_trial_validity(path, ecosystem, bundle=bundle)
    detectors = analyze_trial_detectors(path, ecosystem, bundle=bundle)
    reward, valid = bundle.reward, bundle.reward_valid
    measured, reason = validity["measured"], validity["reason"]
    if reward is not None and not -_MAX_METRIC_ABS <= reward <= _MAX_METRIC_ABS:
        reward, valid, measured, reason = None, False, False, "invalid_reward_magnitude"
    raw_mode = bundle.extra_meta.get("comms_mode")
    return _TrialEntry(
        trial=bundle.trial_name, path=str(path), key=_extract_pairing_key(path, bundle),
        measured=measured, unmeasured_reason=reason, reward=reward, reward_valid=valid,
        cost_usd=cost if cost is not None and 0 <= cost <= _MAX_METRIC_ABS else None,
        tokens=tokens, triggered=frozenset(detectors["triggered"]),
        comms_mode=raw_mode.strip().lower() if isinstance(raw_mode, str) and raw_mode.strip() else None,
    )


def _event_log(trial_dir: Path, ecosystem: str) -> Path | None:
    assert ecosystem != "agent_system"
    if ecosystem == "bespoke":
        return find_bespoke_board_log(trial_dir)
    if ecosystem == "cooperbench":
        return find_cooperbench_event_log(trial_dir)
    return find_olam_event_log(trial_dir)


def _guard_trial(trial_dir: Path, ecosystem: str) -> tuple[int, int, bool, bool]:
    path = _event_log(trial_dir, ecosystem)
    if path is None:
        return 0, 0, False, False
    rows, chain_ok, _ = read_jsonl_static(path, require_seq=(ecosystem != "bespoke"), root=trial_dir)
    unread = denied = 0
    for row in rows:
        kind = row.get("event") or row.get("kind")
        unread += kind == "guard_unread_block"
        denied += kind == "guard_claim_denied"
    return unread, denied, chain_ok is True, chain_ok is False


def _guard_counts(bundle: TrialBundle) -> dict[str, int]:
    if bundle.ecosystem == "agent_system":
        return summarize_agent_system_guard(bundle)
    unread, denied, verified, tampered = _guard_trial(bundle.path, bundle.ecosystem)
    return {
        "unread_blocks": unread, "claim_lock_rejections": denied,
        "chain_verified": int(verified), "chain_tampered": int(tampered),
    }


def _validity(arm: Mapping[str, Any]) -> dict[str, int]:
    reasons = as_map(arm.get("attrition_by_reason"))
    invalid = int(reasons.get("invalid-reward") or 0) + int(reasons.get("invalid_reward_magnitude") or 0)
    return {
        "total": int(arm.get("total_trials") or 0),
        "valid": int(arm.get("measured") or 0),
        "unmeasured": int(arm.get("unmeasured") or 0),
        "stalled": int(reasons.get("stalled-seat") or 0),
        "invalid_reward": invalid,
    }


def _score_arm(name: str, path: Path) -> _ArmEval:
    if not path.is_dir():
        raise ScorecardError(f"arm path is not a directory: {path}")
    trials = discover_trials(path)
    if not trials:
        raise ScorecardError(f"arm {name!r} ({path}) contains no trials")
    assert len(trials) <= MAX_TRIALS
    entries: list[_TrialEntry] = []
    systems: list[dict[str, Any]] = []
    budget = _Budget()
    guard: Counter[str] = Counter()
    for trial_dir, ecosystem in trials:
        if ecosystem in ("bespoke", "olam") and (
            os.path.lexists(trial_dir / "system") or os.path.lexists(trial_dir / "agent/trajectory.json")
        ) and detect_agent_system_trial(trial_dir):
            ecosystem = "agent_system"
        bundle = load_trial_bundle(trial_dir, ecosystem)
        usage, turns, seconds, cost = trial_metrics(bundle)
        entry = _trial_entry(bundle, usage[2], cost)
        entries.append(entry)
        budget.observe(usage, turns, seconds)
        if ecosystem == "agent_system":
            systems.append(_system_record(bundle, entry, usage, turns, seconds))
        guard.update(_guard_counts(bundle))
    entries.sort(key=lambda item: (item.key, item.trial, item.path))
    evaluated = _summarize_arm(name, path, tuple(entries))
    arm = evaluated.summary
    detectors = as_map(arm.get("detector_counts"))
    total = int(arm.get("total_trials") or 0)
    arm.update({
        "role": None,
        "validity": _validity(arm),
        "mean_valid_reward": arm.get("mean_measured_reward"),
        **budget.summary(entries, arm),
        "agent_system_trials": systems,
        "recognized_system_events": sum(row["recognized_events"] for row in systems) if systems else None,
        "guard": {
            "dup_unseen": int(detectors.get("dup_unseen") or 0),
            "batch_blind_act": int(detectors.get("batch_blind_act") or 0),
            **{key: guard[key] for key in _GUARD_EVENT_KEYS},
            "hash_chain_verified": guard["chain_verified"],
            "hash_chain_tampered": guard["chain_tampered"],
            "hash_chain_verification_rate": round(guard["chain_verified"] / total, 6) if guard["chain_verified"] and total else 0.0,
        },
    })
    return evaluated


def _score_arms(specs: list[str]) -> dict[str, Any]:
    if not 2 <= len(specs) <= _MAX_ARMS:
        raise ScorecardError(f"between 2 and {_MAX_ARMS} arm paths are required")
    parsed = [_parse_arm_spec(spec) for spec in specs]
    names = [label or path.resolve().name for label, path in parsed]
    if len(set(names)) != len(names):
        names = [label or str(path) for label, path in parsed]
    if len(set(names)) != len(names):
        raise ScorecardError("arm labels must be distinct")
    evaluated = [_score_arm(name, path) for name, (_, path) in zip(names, parsed, strict=True)]
    report, _ = _build_comparison(evaluated, command="compare", html_path=None, alpha=0.05,
                                  stall_seconds=DEFAULT_STALL_SECONDS, seed=0, require_triad=False)
    return report


def _assign_roles(arms: list[dict[str, Any]], triad: Mapping[str, Any] | None) -> None:
    classified = [_classify_arm_role(arm, {}) for arm in arms]
    counts = Counter(hit[0] for hit in classified if hit is not None)
    for arm, hit in zip(arms, classified, strict=True):
        if hit is not None and counts[hit[0]] == 1:
            arm["role"] = hit[0]
    roles = as_map(triad.get("roles")) if triad is not None else {}
    names = {str(arm["arm"]): arm for arm in arms}
    for role, name in roles.items():
        if isinstance(name, str) and name in names:
            names[name]["role"] = role


def _role_pair(pairs: Sequence[Mapping[str, Any]], left: str, right: str) -> tuple[Mapping[str, Any], bool] | None:
    for pair in pairs:
        if pair.get("arm_a") == left and pair.get("arm_b") == right:
            return pair, False
        if pair.get("arm_a") == right and pair.get("arm_b") == left:
            return pair, True
    return None


def _oriented_number(value: Any, reverse: bool) -> float | None:
    number = finite_float(value)
    if number is None:
        return None
    oriented = -number if reverse else number
    return 0.0 if oriented == 0.0 else round(oriented, 6)


def _comparison(pair: Mapping[str, Any], reverse: bool) -> dict[str, Any]:
    n = int(pair.get("n_paired") or 0)
    a_only = int(pair.get("discordant_a_only") or 0)
    b_only = int(pair.get("discordant_b_only") or 0)
    wins, losses = (b_only, a_only) if reverse else (a_only, b_only)
    at_deltas, pow_deltas = orient_reliability_deltas(pair, reverse)
    return {
        "arm_a": pair.get("arm_b") if reverse else pair.get("arm_a"),
        "arm_b": pair.get("arm_a") if reverse else pair.get("arm_b"),
        "n_paired": n,
        "reward_delta": _oriented_number(pair.get("mean_delta"), reverse),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / n, 6) if n else None,
        "loss_rate": round(losses / n, 6) if n else None,
        "net_win_rate": round((wins - losses) / n, 6) if n else None,
        "cost_delta_usd": _oriented_number(pair.get("cost_delta_usd"), reverse),
        "reward_per_usd_delta": _oriented_number(pair.get("reward_per_usd_delta"), reverse),
        "pass_at_k_deltas": at_deltas,
        "pass_pow_k_deltas": pow_deltas,
    }


def _comparisons(arms: Sequence[Mapping[str, Any]], pairs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    roles = {str(arm["role"]): str(arm["arm"]) for arm in arms if arm.get("role") is not None}
    result = {}
    for key in _PASS_COMPARISONS:
        left_role, right_role = key.split("_vs_")
        if left_role not in roles or right_role not in roles:
            continue
        found = _role_pair(pairs, roles[left_role], roles[right_role])
        if found is not None:
            result[key] = _comparison(*found)
    return result


def _guard_failure(team: Mapping[str, Any], guard: Mapping[str, Any]) -> list[str]:
    team_guard, guard_guard = as_map(team["guard"]), as_map(guard["guard"])
    return [name for name in _COORDINATION_DETECTORS if int(team_guard.get(name) or 0) > 0 and int(guard_guard.get(name) or 0) == 0]


def _verdict(arms: Sequence[Mapping[str, Any]], comparisons: Mapping[str, Any]) -> dict[str, Any]:
    team_pair = as_map(comparisons.get("Sk_vs_S1"))
    if not team_pair or int(team_pair.get("n_paired") or 0) < 1 or team_pair.get("reward_delta") is None:
        return {"code": "insufficient_valid_trials", "text": "There are not enough measured paired trials for a verdict.", "reasons": ["No measured paired Sk-versus-S1 reward contrast is available; unmeasured trials are not counted as zero."]}
    roles = {str(arm["role"]): arm for arm in arms if arm.get("role") is not None}
    guard_pair = as_map(comparisons.get("Sk_guard_vs_Sk"))
    guard_delta = finite_float(guard_pair.get("reward_delta"))
    failures = _guard_failure(roles["Sk"], roles["Sk_guard"]) if "Sk" in roles and "Sk_guard" in roles else []
    if guard_delta is not None and guard_delta > 0.0 and int(guard_pair.get("n_paired") or 0) > 0 and failures:
        return {"code": "guard_eliminated_coordination_failure", "text": "In the controlled arm contrast, the guard had higher paired reward and no observed team coordination failures.", "reasons": [f"Sk_guard versus Sk paired reward delta is {guard_delta:+.6f} across {guard_pair['n_paired']} trials.", f"Sk has {', '.join(failures)} evidence; Sk_guard has none."]}
    delta = float(team_pair["reward_delta"])
    if delta > 0.0:
        return {"code": "team_beats_solo_matched_budget", "text": "In the controlled matched-budget contrast, the coordinated team beat the solo arm.", "reasons": [f"Sk versus S1 paired reward delta is {delta:+.6f} across {team_pair['n_paired']} measured pairs."]}
    return {"code": "no_net_gain_over_solo", "text": "The coordinated team did not beat the solo arm on measured paired trials.", "reasons": [f"Sk versus S1 paired reward delta is {delta:+.6f} across {team_pair['n_paired']} measured pairs."]}


def run_scorecard(*, root: Path | None = None, arm_specs: list[str] | None = None, html_path: Path | None = None) -> dict[str, Any]:
    has_specs = isinstance(arm_specs, list) and bool(arm_specs)
    if (root is None) == (not has_specs):
        raise ScorecardError("exactly one of root or nonempty arm_specs is required")
    specs, root_text = _root_specs(Path(root)) if root is not None else (arm_specs, None)
    assert specs is not None
    try:
        compared = _score_arms(specs)
        arms = sorted(compared["arms"], key=lambda item: str(item["arm"]))
        triad = compared.get("triad")
        _assign_roles(arms, triad)
        comparisons = _comparisons(arms, compared["pairs"])
        verdict = _verdict(arms, comparisons)
        report = {"schema": "campaign-pace-scorecard/v1", "command": "scorecard", "root": root_text, "arms": arms, "comparisons": comparisons, "verdict": verdict, "triad": triad, "passed": verdict["code"] in ("guard_eliminated_coordination_failure", "team_beats_solo_matched_budget")}
        canonical_json(report, max_nodes=MAX_REPORT_JSON_NODES)
        if html_path is not None:
            atomic_write_text(Path(html_path), render_scorecard_html(report))
        return report
    except ScorecardError:
        raise
    except (InputError, OSError, ValueError, TypeError) as exc:
        raise ScorecardError(str(exc)) from None


def _num(value: Any, digits: int = 4, signed: bool = False) -> str:
    number = finite_float(value)
    if number is None:
        return "n/a"
    return format(number, f"+.{digits}f" if signed else f".{digits}f")


def _money(value: Any) -> str:
    number = finite_float(value)
    return "n/a" if number is None else f"USD {number:.4f}"


def _filter_row(values: Iterable[Any], cells: Iterable[str]) -> str:
    label = esc(" ".join(str(value) for value in values))
    return f'<tr data-filter="{label}">' + "".join(cells) + "</tr>"


def _arm_table(arms: Sequence[Mapping[str, Any]]) -> str:
    rows = []
    for arm in arms:
        validity, tokens = as_map(arm.get("validity")), as_map(arm.get("tokens"))
        cells = (
            f"<td><strong>{esc(arm.get('arm'))}</strong></td><td>{esc(arm.get('role') or 'unclassified')}</td>",
            f'<td class="num">{esc(validity.get("valid"))} / {esc(validity.get("total"))}</td>',
            f'<td class="num">{esc(_num(arm.get("mean_valid_reward")))}</td>',
            f'<td class="num">{esc(_num(tokens.get("mean_input"), 1))}</td><td class="num">{esc(_num(tokens.get("mean_output"), 1))}</td><td class="num">{esc(_num(tokens.get("mean_total"), 1))}</td>',
            f'<td class="num">{esc(_money(arm.get("mean_measured_cost_usd")))}</td>',
            *(f'<td class="num">{esc(_num(arm.get(key)))}</td>' for key in
              ("mean_turns", "turns_per_minute", "reward_per_100k_tokens")),
        )
        rows.append(_filter_row((arm.get("arm"), arm.get("role")), cells))
    head = "<tr><th>Arm</th><th>Role</th><th>Valid / total</th><th>Mean valid reward</th><th>Mean input tokens</th><th>Mean output tokens</th><th>Mean total tokens</th><th>Mean measured cost</th><th>Mean turns</th><th>Turns / minute</th><th>Reward / 100k tokens</th></tr>"
    return f"<table><thead>{head}</thead><tbody>{''.join(rows)}</tbody></table>"


def _system_table(arms: Sequence[Mapping[str, Any]]) -> str:
    rows = []
    for arm in arms:
        for trial in as_list(arm.get("agent_system_trials")):
            services = ", ".join(f"{name}: {count}" for name, count in trial["services"].items())
            grades = ", ".join(f"{g['step']}/{g['worker']}: {_num(g['reward'])}" for g in trial["grades"])
            labels = (arm["arm"], trial["trial"], trial["task"], trial["system"])
            cells = (*labels, trial["agent_count"], trial["recognized_events"], services,
                     _num(trial["reward"]), grades)
            rows.append(_filter_row((*labels, services), (f"<td>{esc(v)}</td>" for v in cells)))
    if not rows:
        return ""
    head = "<tr><th>Arm</th><th>Trial</th><th>Task</th><th>System</th><th>Agents</th><th>Recognized events</th><th>Events by service</th><th>Measured reward</th><th>Step / worker grades</th></tr>"
    return f"<h2>AgentSystem trials</h2><table><thead>{head}</thead><tbody>{''.join(rows)}</tbody></table>"


def _comparison_table(comparisons: Mapping[str, Any]) -> str:
    rows = []
    for key in _PASS_COMPARISONS:
        pair = comparisons.get(key)
        if not isinstance(pair, Mapping):
            continue
        cells = (
            f"<td>{esc(key)}</td><td>{esc(pair.get('arm_a'))} vs {esc(pair.get('arm_b'))}</td>",
            f'<td class="num">{esc(pair.get("n_paired"))}</td><td class="num">{esc(_num(pair.get("reward_delta"), signed=True))}</td>',
            f'<td class="num">{esc(pair.get("wins"))}</td><td class="num">{esc(pair.get("losses"))}</td><td class="num">{esc(_num(pair.get("net_win_rate"), signed=True))}</td>',
            f'<td class="num">{esc(_money(pair.get("cost_delta_usd")))}</td><td class="num">{esc(_num(pair.get("reward_per_usd_delta"), signed=True))}</td>',
        )
        rows.append(_filter_row((key, pair.get("arm_a"), pair.get("arm_b")), cells))
    head = "<tr><th>Contrast</th><th>Arms</th><th>Pairs</th><th>Reward delta</th><th>Wins</th><th>Losses</th><th>Net win rate</th><th>Cost delta</th><th>Reward / USD delta</th></tr>"
    return f"<table><thead>{head}</thead><tbody>{''.join(rows)}</tbody></table>"


def _guard_table(arms: Sequence[Mapping[str, Any]]) -> str:
    rows = []
    for arm in arms:
        guard = as_map(arm.get("guard"))
        cells = tuple(f'<td class="num">{esc(guard.get(key))}</td>' for key in ("dup_unseen", "batch_blind_act", "unread_blocks", "claim_lock_rejections", "hash_chain_verified", "hash_chain_tampered", "hash_chain_verification_rate"))
        gates = tuple(f'<td class="num">{esc(guard.get(f"{gate}_events"))} ({esc(guard.get(f"{gate}_rejections"))})</td>' for gate in ("barrier", "review"))
        rows.append(_filter_row((arm.get("arm"), arm.get("role")), (f"<td>{esc(arm.get('arm'))}</td><td>{esc(arm.get('role') or 'unclassified')}</td>", *cells, *gates)))
    head = "<tr><th>Arm</th><th>Role</th><th>Duplicate unseen</th><th>Batch blind act</th><th>Unread blocks</th><th>Claim lock rejections</th><th>Chains verified</th><th>Chains tampered</th><th>Verification rate</th><th>Barrier events (rejected)</th><th>Review events (rejected)</th></tr>"
    return f"<table><thead>{head}</thead><tbody>{''.join(rows)}</tbody></table>"


def _json_blob(report: Mapping[str, Any]) -> str:
    encoded = sanitize_surrogates(canonical_json(report, max_nodes=MAX_REPORT_JSON_NODES))
    return encoded.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def render_scorecard_html(report: Mapping[str, Any]) -> str:
    arms = [arm for arm in as_list(report.get("arms")) if isinstance(arm, Mapping)]
    verdict, comparisons = as_map(report.get("verdict")), as_map(report.get("comparisons"))
    valid = sum(int(as_map(arm.get("validity")).get("valid") or 0) for arm in arms)
    total = sum(int(as_map(arm.get("validity")).get("total") or 0) for arm in arms)
    cards = (("Arms", len(arms)), ("Measured valid / total", f"{valid} / {total}"), ("Role contrasts", len(comparisons)), ("Verdict", verdict.get("code")))
    cards_html = '<div class="cards">' + "".join(f'<div class="card"><div class="label">{esc(label)}</div><div class="value">{esc(value)}</div></div>' for label, value in cards) + "</div>"
    reasons = "".join(f"<li>{esc(reason)}</li>" for reason in as_list(verdict.get("reasons")))
    return (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f'<meta http-equiv="Content-Security-Policy" content="{_CSP}"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Campaign PACE Scorecard</title><style>{_CSS}</style></head><body>"
        f"<header><h1>Campaign PACE Scorecard</h1><div class=\"meta\">{esc(report.get('schema'))}</div></header>{cards_html}"
        f'<section class="card verdict"><div class="label">Verdict</div><h2>{esc(verdict.get("text"))}</h2><ul class="reasons">{reasons}</ul></section>'
        '<div class="toolbar"><input id="scorecard-filter" type="search" placeholder="Filter arms, roles, and contrasts" aria-label="Filter scorecard rows"></div>'
        f"<h2>Arm scorecard</h2><div style=\"overflow-x:auto\">{_arm_table(arms)}</div>"
        '<p class="meta">Turns / minute uses trials with observed turns and a positive execution duration. '
        'Reward / 100k tokens uses measured trials with a known token total. Each rate divides sums over the same trials.</p>'
        f"{_system_table(arms)}<h2>Role comparisons</h2>{_comparison_table(comparisons)}{reliability_section_html(arms, comparisons)}"
        f"<h2>Guard impact and chain integrity</h2>{_guard_table(arms)}"
        f'<script id="campaign-scorecard" type="application/json">{_json_blob(report)}</script><script>{_JS}</script></body></html>'
    )
