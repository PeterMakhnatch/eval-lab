from __future__ import annotations

import base64
import hashlib
import math
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from campaign import _scorecard_reliability as reliability
from campaign import scorecard
from campaign.sim_scorecard_fixture import RfcSpec, write_rfc_trial
from campaign.sim_spend import Checks
from seatcore.chain import canonical_json
from worldwatch._trial import load_trial_bundle
from worldwatch.sim_fixture import encode_jsonl, iso_at, seal_chain, write_olam_trial

MUTATIONS = {
    "reliability-pow-sign-flipped": "reliability-delta-orientation-symmetry",
    "reliability-barrier-aggregation-dropped": "reliability-coordkit-exact-counts",
    "reliability-tamper-reset-skipped": "reliability-tampered-chain-not-verified",
    "reliability-html-label-unescaped": "reliability-html-escapes-hostile-input",
    "reliability-symlink-followed": "reliability-escaping-symlink-rejected",
}
SEEDS = (1_124_013, 1_124_014)
_HUNT_STRIDE = 16
_SCRIPT = "<script>alert(1)</script>"
_ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"
_LONE = "\ud800x\udfff"
_CANARY = "OUTSIDE_LOG_CANARY"
_PACE_ARMS = ("solo-x3", "indep-3", "team-3", "team-3-guard")
_PACE_ROLES = ("S1", "S0k", "Sk", "Sk_guard")
_PASS_ODDS = (0.35, 0.45, 0.65, 1.0)
_CONTRASTS = ("S0k_vs_S1", "Sk_vs_S1", "Sk_vs_S0k", "Sk_guard_vs_Sk")
_RELIABILITY_KEYS = ("min_measured_per_key", "pass_at_k", "pass_pow_k", "consistency_gap")
_DELTA_KEYS = ("arm_a", "arm_b", "pass_at_k_deltas", "pass_pow_k_deltas")
_RFC_ARMS = ("solo", "team", "team-guard")
_EVENT_KEYS = (
    "unread_blocks", "claim_lock_rejections", "barrier_events", "barrier_rejections",
    "review_events", "review_rejections",
)
_CHAIN_KEYS = ("hash_chain_verified", "hash_chain_tampered", "hash_chain_verification_rate")
_GATE_KINDS = {
    "barriers": ("barriers.create", "barriers.arrive"),
    "reviews": ("reviews.open", "reviews.vote", "reviews.revise"),
    "claims": ("claims.acquire", "claims.renew", "claims.release"),
}
_NOISE_KINDS = ("msg", "tasks.claim-next", "world.notice", "barriers", "reviews", "claims", "claim.acquire")
_HEADING = "<h2>Reliability (pass@k and pass^k)</h2>"
_GUARD_HEADING = "<h2>Guard impact and chain integrity</h2>"
_GATE_HEADERS = ("<th>Barrier events (rejected)</th>", "<th>Review events (rejected)</th>")
_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_NOTE_MARK = b'"note":"'
_NOTE_HEX = 8

Outcomes = dict[str, list[list[bool | None]]]


@dataclass(frozen=True)
class _Mix:
    barriers: int
    barrier_rejected: int
    reviews: int
    review_rejected: int
    claims: int
    claim_rejected: int
    unread: int
    denied: int

    def counts(self) -> dict[str, int]:
        return {
            "unread_blocks": self.unread, "claim_lock_rejections": self.claim_rejected + self.denied,
            "barrier_events": self.barriers, "barrier_rejections": self.barrier_rejected,
            "review_events": self.reviews, "review_rejections": self.review_rejected,
        }


@dataclass(frozen=True)
class _RfcTruth:
    output: Path
    arms: dict[str, dict[str, int]]
    tampered: Path
    symlinked: Path
    symlinked_counts: dict[str, int]


class _Recorder:
    def __init__(self) -> None:
        self.step = "start"
        self.checks = 0
        self.failures: list[tuple[str, str, str]] = []

    def check(self, ok: bool, invariant: str, detail: str) -> None:
        self.checks += 1
        if not ok and len(self.failures) < 64:
            self.failures.append((self.step, invariant, detail))


def _pace_plan(rng: Random) -> Outcomes:
    tasks = rng.randint(2, 3)
    plan: Outcomes = {}
    for arm, odds in zip(_PACE_ARMS, _PASS_ODDS, strict=True):
        floor = rng.randint(2, 4)
        rows: list[list[bool | None]] = []
        for _ in range(tasks):
            outcomes: list[bool | None] = [rng.random() < odds for _ in range(floor + rng.randint(0, 1))]
            if rng.random() < 0.3:
                outcomes.insert(rng.randrange(len(outcomes) + 1), None)
            rows.append(outcomes)
        plan[arm] = rows
    plan["team-3"][0][0] = False
    assert all(outcome for task in plan["team-3-guard"] for outcome in task if outcome is not None)
    return plan


def _write_pace(output: Path, plan: Outcomes, t0: float) -> None:
    for arm_index, arm in enumerate(_PACE_ARMS):
        seats = ("p1",) if arm_index == 0 else ("p1", "p2")
        for task, outcomes in enumerate(plan[arm], start=1):
            for attempt, outcome in enumerate(outcomes):
                name = f"pace__matched__i{task:02d}__run{attempt:02d}x{arm_index}"
                write_olam_trial(
                    output / arm / name, trial_name=name, seats=seats,
                    reward=None if outcome is None else float(outcome), reward_valid=outcome is not None,
                    cost_per_seat=0.01, t0=t0 + arm_index * 10_000 + task * 1_000 + attempt * 100,
                )


def _label(arm: str) -> str:
    return arm + _SCRIPT if arm == "team-3" else arm


def _pace_specs(output: Path, *, flipped: bool = False) -> list[str]:
    specs = [f"{_label(arm)}={output / arm}" for arm in _PACE_ARMS]
    return specs[::-1] if flipped else specs


def _arm(report: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [arm for arm in report["arms"] if arm["arm"] == name]
    assert len(matches) == 1
    return matches[0]


def _eligible_ks(limit: int) -> list[int]:
    assert 1 <= limit <= 64
    ks = {1, *range(5, limit + 1, 5)}
    ks.update(1 << exponent for exponent in range(1, 7) if (1 << exponent) <= limit)
    return sorted(ks)


def _oracle(tasks: list[list[bool | None]]) -> dict[str, Any]:
    measured = [[outcome for outcome in outcomes if outcome is not None] for outcomes in tasks]
    counts = [(len(outcomes), sum(outcomes)) for outcomes in measured if outcomes]
    floor = min(n for n, _ in counts)
    summary: dict[str, Any] = {"min_measured_per_key": floor, "pass_at_k": {}, "pass_pow_k": {}, "consistency_gap": {}}
    for k in _eligible_ks(floor):
        some = sum(1 - Fraction(math.comb(n - c, k), math.comb(n, k)) for n, c in counts) / len(counts)
        every = sum(Fraction(math.comb(c, k), math.comb(n, k)) for n, c in counts) / len(counts)
        summary["pass_at_k"][str(k)] = round(float(some), 6)
        summary["pass_pow_k"][str(k)] = round(float(every), 6)
        summary["consistency_gap"][str(k)] = round(float(some - every), 6)
    return summary


def _check_estimates(run: Checks, report: dict[str, Any], oracle: dict[str, dict[str, Any]]) -> None:
    arms = {arm: _arm(report, _label(arm)) for arm in _PACE_ARMS}
    observed = {arm: {key: arms[arm][key] for key in _RELIABILITY_KEYS} for arm in _PACE_ARMS}
    roles = tuple(arms[arm]["role"] for arm in _PACE_ARMS)
    run.step = "reliability/estimates"
    run.check(roles == _PACE_ROLES, "reliability-pace-roles-assigned", repr(roles))
    run.check(observed == oracle, "reliability-arm-estimates-exact", repr({"observed": observed, "oracle": oracle}))
    ordered = True
    for summary in observed.values():
        some, every, gap = summary["pass_at_k"], summary["pass_pow_k"], summary["consistency_gap"]
        ks = sorted(some, key=int)
        ordered &= list(some) == ks == list(every) == list(gap) and int(ks[-1]) <= summary["min_measured_per_key"]
        ordered &= all(1.0 >= some[k] >= every[k] >= 0.0 and gap[k] >= 0.0 for k in ks)
        ordered &= all(some[a] <= some[b] and every[a] >= every[b] for a, b in zip(ks, ks[1:], strict=False))
    run.check(ordered, "reliability-pass-at-k-dominates-pass-pow-k", repr(observed))


def _expected_deltas(left: dict[str, Any], right: dict[str, Any], field: str) -> dict[str, float]:
    return {k: round(left[field][k] - right[field][k], 6) + 0.0 for k in left[field] if k in right[field]}


def _check_deltas(
    run: Checks, forward: dict[str, Any], flipped: dict[str, Any], oracle: dict[str, dict[str, Any]],
) -> None:
    by_role = dict(zip(_PACE_ROLES, _PACE_ARMS, strict=True))
    expected: dict[str, dict[str, Any]] = {}
    for key in _CONTRASTS:
        left, right = (by_role[role] for role in key.split("_vs_"))
        expected[key] = {
            "arm_a": _label(left), "arm_b": _label(right),
            "pass_at_k_deltas": _expected_deltas(oracle[left], oracle[right], "pass_at_k"),
            "pass_pow_k_deltas": _expected_deltas(oracle[left], oracle[right], "pass_pow_k"),
        }
    observed, mirrored = (
        {key: {field: pair[field] for field in _DELTA_KEYS} for key, pair in report["comparisons"].items()}
        for report in (forward, flipped)
    )
    run.step = "reliability/deltas"
    run.check(observed == expected, "reliability-contrast-deltas-exact", repr({"observed": observed, "expected": expected}))
    guard_gain = expected["Sk_guard_vs_Sk"]["pass_pow_k_deltas"]["1"]
    symmetric = observed == mirrored and set(observed) == set(_CONTRASTS) and guard_gain > 0.0
    symmetric &= forward["arms"] == flipped["arms"] and forward["verdict"] == flipped["verdict"]
    run.check(symmetric, "reliability-delta-orientation-symmetry", repr({"forward": observed, "flipped": mirrored}))


def _check_orientation(run: Checks, rng: Random) -> None:
    ks = sorted(rng.sample((1, 2, 4, 5, 8, 10, 16, 32), rng.randint(2, 6)))
    some = {str(k): round(rng.uniform(-1.0, 1.0), 6) for k in reversed(ks)}
    every = {str(k): round(rng.uniform(-1.0, 1.0), 6) for k in ks}
    some[str(ks[0])], every[str(ks[-1])] = 0.0, -0.0
    pair = {"pass_at_k_deltas": {**some, "64": 0.5}, "pass_pow_k_deltas": {"128": 0.5, **every}}
    forward = reliability.orient_reliability_deltas(pair, False)
    reverse = reliability.orient_reliability_deltas(pair, True)
    order = [str(k) for k in ks]
    ok = all(list(part) == order for part in (*forward, *reverse))
    ok &= forward == (some, every) and all(reverse[i][k] == -forward[i][k] for i in (0, 1) for k in order)
    ok &= all(math.copysign(1.0, value) == 1.0 for part in (*forward, *reverse) for value in part.values() if value == 0.0)
    ok &= reliability.orient_reliability_deltas({"pass_at_k_deltas": [1], "pass_pow_k_deltas": every}, True) == ({}, {})
    refused = 0
    for bad in ({"01": 0.1}, {"1": float("nan")}, {"1": True}, {"-1": 0.1}, {"k": 0.1}):
        try:
            reliability.orient_reliability_deltas({"pass_at_k_deltas": bad, "pass_pow_k_deltas": bad}, False)
        except ValueError:
            refused += 1
    run.step = "reliability/orientation"
    run.check(ok and refused == 5, "reliability-orientation-antisymmetric-and-normalized",
              repr({"forward": forward, "reverse": reverse, "refused": refused}))


def _section(document: str) -> str:
    start, end = document.find(_HEADING), document.find(_GUARD_HEADING)
    return document[start:end] if 0 <= start < end else ""


def _check_csp(run: Checks, document: str) -> None:
    meta = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', document)
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", document, flags=re.S | re.I)
    executable = [body for attrs, body in scripts if "application/json" not in attrs.lower()]
    csp = meta.group(1) if meta is not None else ""
    digest = base64.b64encode(hashlib.sha256("".join(executable).encode("utf-8")).digest()).decode("ascii")
    directive = csp.split("script-src", 1)[1].split(";", 1)[0] if "script-src" in csp else ""
    ok = len(scripts) == 2 and len(executable) == 1 and "default-src 'none'" in csp
    ok &= directive.strip() == f"'sha256-{digest}'" and "http://" not in document and "https://" not in document
    run.check(ok, "reliability-html-csp-sha256-preserved", csp)


def _check_html(run: Checks, document: str, report: dict[str, Any], oracle: dict[str, dict[str, Any]]) -> None:
    section = _section(document)
    run.step = "reliability/html"
    placed = document.count(_HEADING) == 1 and section.startswith(_HEADING)
    placed &= section == reliability.reliability_section_html(report["arms"], report["comparisons"])
    placed &= section.count("<tr data-filter=") == len(_PACE_ARMS) + len(_CONTRASTS) and section.count("<tr>") == 2
    placed &= 'id="scorecard-filter"' in document and f'<tr data-filter="{_label("team-3").replace(_SCRIPT, _ESCAPED)} Sk">' in section
    run.check(placed, "reliability-html-section-present", f"section chars {len(section)}")
    shown = True
    for arm in _PACE_ARMS:
        some, every, gap = (oracle[arm][key] for key in _RELIABILITY_KEYS[1:])
        top = max(some, key=int)
        shown &= f'<td class="num">{some["1"]:.4f}</td><td class="num">{every["1"]:.4f}</td>' in section
        shown &= f"k={top}: {some[top]:.4f} / {every[top]:.4f} / {gap[top]:.4f}</td>" in section
    gain = _expected_deltas(oracle["team-3-guard"], oracle["team-3"], "pass_pow_k")["1"]
    shown &= f"k=1: {gain:+.4f}" in section
    run.check(shown, "reliability-html-values-match-oracle", f"section chars {len(section)}")
    escaped = _SCRIPT not in document and "<script>alert" not in document and section.count(_ESCAPED) >= 4
    escaped &= _SURROGATE_RE.search(document) is None
    run.check(escaped, "reliability-html-escapes-hostile-input", f"html chars {len(document)}")
    run.check("\\$" not in document, "reliability-html-no-backslash-dollar", f"html chars {len(document)}")
    _check_csp(run, document)


def _check_hostile_section(run: Checks) -> None:
    arms = [{
        "arm": f"a{_SCRIPT}{_LONE}", "role": f"r{_SCRIPT}", "min_measured_per_key": _SCRIPT,
        "pass_at_k": {"1": 0.5, _SCRIPT: 1.0, "01": 0.9, "2": "<b>"}, "pass_pow_k": {"1": float("nan")},
        "consistency_gap": {_SCRIPT: _SCRIPT},
    }]
    comparisons = {
        f"c{_SCRIPT}{_LONE}": {
            "arm_a": _SCRIPT, "arm_b": "cost\\$", "pass_at_k_deltas": {"1": -0.25, _SCRIPT: 1.0},
            "pass_pow_k_deltas": {str(k): 0.0 for k in range(1, 12)},
        },
        "no-deltas": {"arm_a": _SCRIPT}, "not-a-pair": _SCRIPT,
    }
    section = reliability.reliability_section_html(arms, comparisons)
    safe = "<script" not in section and "<b>" not in section and _SURROGATE_RE.search(section) is None
    safe &= section.count(_ESCAPED) >= 6 and "\ufffd" in section and section.count("<tr data-filter=") == 2
    safe &= "k=2: n/a / n/a / n/a" in section and "k=1: -0.2500" in section and "(3 more k values in JSON)" in section
    run.step = "reliability/hostile-section"
    run.check(safe, "reliability-html-escapes-hostile-input", f"section chars {len(section)}")
    run.check("$" not in section and "\\$" not in section and "cost&#36;" in section, "reliability-html-no-backslash-dollar", f"section chars {len(section)}")


def _check_determinism(run: Checks, output: Path, html_path: Path, first: dict[str, Any], first_html: bytes) -> None:
    second = scorecard.run_scorecard(arm_specs=_pace_specs(output), html_path=html_path)
    digests = tuple(
        hashlib.sha256(payload).hexdigest()
        for payload in (canonical_json(first).encode("utf-8"), canonical_json(second).encode("utf-8"), first_html, html_path.read_bytes())
    )
    run.step = "reliability/determinism"
    run.check(digests[0] == digests[1], "reliability-canonical-json-deterministic", repr(digests[:2]))
    run.check(digests[2] == digests[3], "reliability-html-byte-identical", repr(digests[2:]))


def _check_pace(run: Checks, output: Path, plan: Outcomes, html_path: Path) -> None:
    forward = scorecard.run_scorecard(arm_specs=_pace_specs(output), html_path=html_path)
    document = html_path.read_bytes()
    flipped = scorecard.run_scorecard(arm_specs=_pace_specs(output, flipped=True))
    oracle = {arm: _oracle(plan[arm]) for arm in _PACE_ARMS}
    _check_estimates(run, forward, oracle)
    _check_deltas(run, forward, flipped, oracle)
    _check_html(run, document.decode("utf-8"), forward, oracle)
    _check_determinism(run, output, html_path, forward, document)


def _mix(rng: Random) -> _Mix:
    barriers, reviews, claims = rng.randint(1, 6), rng.randint(1, 6), rng.randint(1, 6)
    return _Mix(
        barriers, rng.randint(0, barriers), reviews, rng.randint(0, reviews),
        claims, rng.randint(0, claims), rng.randint(0, 3), rng.randint(0, 3),
    )


def _command_rows(mix: _Mix, rng: Random, t0: float) -> list[dict[str, Any]]:
    plan: list[tuple[str, bool]] = []
    for family, total, rejected in (
        ("barriers", mix.barriers, mix.barrier_rejected), ("reviews", mix.reviews, mix.review_rejected),
        ("claims", mix.claims, mix.claim_rejected),
    ):
        plan.extend([(rng.choice(_GATE_KINDS[family]), index >= rejected) for index in range(total)])
    plan.extend([("guard_unread_block", False)] * mix.unread + [("guard_claim_denied", False)] * mix.denied)
    plan.extend([(rng.choice(_NOISE_KINDS), rng.random() < 0.5) for _ in range(rng.randint(1, 4))])
    rng.shuffle(plan)
    assert 4 <= len(plan) <= 28
    rows = []
    for index, (kind, ok) in enumerate(plan):
        label = "event" if kind.startswith("guard_") and rng.random() < 0.5 else "kind"
        rows.append({
            "t": t0 + index + 1.0, "seat": rng.choice(("lead", "worker")), label: kind, "method": "POST",
            "status": 200 if ok else 409, "ok": ok, "note": f"{rng.getrandbits(4 * _NOTE_HEX):0{_NOTE_HEX}x}",
        })
    return rows


def _write_chain(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode_jsonl(seal_chain(rows)))


def _flip_byte(path: Path, rng: Random) -> None:
    lines = path.read_bytes().split(b"\n")
    assert lines[-1] == b"" and 2 <= len(lines) <= 64
    index = rng.randrange(len(lines) - 1)
    at = lines[index].index(_NOTE_MARK) + len(_NOTE_MARK) + rng.randrange(_NOTE_HEX)
    swapped = b"1" if lines[index][at:at + 1] == b"0" else b"0"
    lines[index] = lines[index][:at] + swapped + lines[index][at + 1:]
    before = path.read_bytes()
    path.write_bytes(b"\n".join(lines))
    after = path.read_bytes()
    assert len(before) == len(after) and sum(a != b for a, b in zip(before, after, strict=True)) == 1


def _write_named(trial: Path, rng: Random, t0: float) -> dict[str, int]:
    total = rng.randint(1, 4)
    rejected = rng.randint(0, total)
    rows = [
        {"t": t0 + 50.0 + index, "seat": "worker", "kind": "barriers.arrive", "ok": index >= rejected}
        for index in range(total)
    ]
    (trial / "system/coordkit/barriers.arrive.jsonl").write_bytes(encode_jsonl(rows))
    return {"barrier_events": total, "barrier_rejections": rejected}


def _rfc_trial(arm: Path, index: int, reward: float, agents: tuple[str, ...], t0: float) -> Path:
    window = (iso_at(t0), iso_at(t0 + 60.0))
    steps, tokens = (2,) * len(agents), (300,) * len(agents)
    write_rfc_trial(arm, RfcSpec(
        index, "rfc-reliability", "coordkit-team", False, reward, agents, steps, tokens, 0.01,
        window, window, 1, 0, 0, "board", (),
    ), t0)
    return arm / f"rfc__matched__i{index:02d}"


def _total(*parts: dict[str, int]) -> dict[str, int]:
    return {key: sum(part.get(key, 0) for part in parts) for key in _EVENT_KEYS}


def _build_rfc(root: Path, rng: Random, t0: float) -> _RfcTruth:
    output, pair, log = root / "rfc/output", ("lead", "worker"), "system/coordkit/commands.jsonl"
    for index in (1, 2):
        _rfc_trial(output / "solo", index, float(rng.random() < 0.5), ("lead",), t0 + index * 100)
    mixes = [_mix(rng) for _ in range(5)]
    verified = _rfc_trial(output / "team", 1, 1.0, pair, t0 + 1_000)
    _write_chain(verified / log, _command_rows(mixes[0], rng, t0 + 1_000))
    named = _write_named(verified, rng, t0 + 1_000)
    tampered = _rfc_trial(output / "team", 2, 0.0, pair, t0 + 2_000)
    _write_chain(tampered / log, _command_rows(mixes[1], rng, t0 + 2_000))
    _write_chain(tampered / "system/coordkit/audit.jsonl", _command_rows(mixes[2], rng, t0 + 2_100))
    _flip_byte(tampered / log, rng)
    clean = _rfc_trial(output / "team-guard", 1, 1.0, pair, t0 + 3_000)
    _write_chain(clean / log, _command_rows(mixes[3], rng, t0 + 3_000))
    symlinked = _rfc_trial(output / "team-guard", 2, 1.0, pair, t0 + 4_000)
    _write_chain(symlinked / "system/coordkit/audit.jsonl", _command_rows(mixes[4], rng, t0 + 4_000))
    outside = root / "outside/commands.jsonl"
    _write_chain(outside, [{**row, "note": _CANARY} for row in _command_rows(_mix(rng), rng, t0 + 4_100)])
    os.symlink(outside, symlinked / log)
    arms = {
        "solo": _total(),
        "team": _total(mixes[0].counts(), named, mixes[1].counts(), mixes[2].counts()),
        "team-guard": _total(mixes[3].counts(), mixes[4].counts()),
    }
    return _RfcTruth(output, arms, tampered, symlinked, mixes[4].counts())


def _check_rfc(run: Checks, truth: _RfcTruth, html_path: Path) -> None:
    specs = [f"{arm}={truth.output / arm}" for arm in _RFC_ARMS]
    report = scorecard.run_scorecard(arm_specs=specs, html_path=html_path)
    document = html_path.read_text(encoding="utf-8")
    guards = {arm: _arm(report, arm)["guard"] for arm in _RFC_ARMS}
    observed = {arm: {key: guards[arm][key] for key in _EVENT_KEYS} for arm in _RFC_ARMS}
    chains = {arm: tuple(guards[arm][key] for key in _CHAIN_KEYS) for arm in _RFC_ARMS}
    run.step = "reliability/coordkit"
    run.check(observed == truth.arms, "reliability-coordkit-exact-counts", repr({"observed": observed, "expected": truth.arms}))
    run.check(chains["team-guard"] == (1, 0, 0.5) and chains["solo"] == (0, 0, 0.0),
              "reliability-verified-chain-counted", repr(chains))
    tampered = reliability.summarize_agent_system_guard(load_trial_bundle(truth.tampered, "agent_system"))
    flags = (tampered["chain_verified"], tampered["chain_tampered"])
    run.check(chains["team"] == (1, 1, 0.5) and flags == (0, 1), "reliability-tampered-chain-not-verified",
              repr({"arm": chains["team"], "trial": flags}))
    symlinked = reliability.summarize_agent_system_guard(load_trial_bundle(truth.symlinked, "agent_system"))
    guard_arm = _arm(report, "team-guard")
    rejected = symlinked == {**truth.symlinked_counts, "chain_verified": 0, "chain_tampered": 0}
    rejected &= _CANARY not in document and _CANARY not in canonical_json(report)
    rejected &= guard_arm["validity"]["valid"] == 1 and guard_arm["attrition_by_reason"] == {"corrupt-world-log": 1}
    run.check(rejected, "reliability-escaping-symlink-rejected", repr({"trial": symlinked, "validity": guard_arm["validity"]}))
    team = truth.arms["team"]
    cells = f'<td class="num">{team["barrier_events"]} ({team["barrier_rejections"]})</td>'
    cells += f'<td class="num">{team["review_events"]} ({team["review_rejections"]})</td></tr>'
    shown = all(header in document for header in _GATE_HEADERS) and cells in document and _HEADING in document
    run.check(shown, "reliability-guard-table-gate-columns", cells)


@contextmanager
def _inject(mutation: str | None) -> Iterator[None]:
    if mutation is None:
        yield
        return
    if mutation == "reliability-pow-sign-flipped":
        orient = scorecard.orient_reliability_deltas

        def flipped(pair: Any, reverse: bool) -> tuple[dict[str, float], dict[str, float]]:
            some, every = orient(pair, reverse)
            return some, ({k: -value for k, value in every.items()} if reverse else every)

        with patch.object(scorecard, "orient_reliability_deltas", flipped):
            yield
        return
    if mutation == "reliability-barrier-aggregation-dropped":
        summarize = scorecard.summarize_agent_system_guard

        def dropped(bundle: Any) -> dict[str, int]:
            return {key: value for key, value in summarize(bundle).items() if key != "barrier_events"}

        with patch.object(scorecard, "summarize_agent_system_guard", dropped):
            yield
        return
    if mutation == "reliability-tamper-reset-skipped":
        with patch.object(reliability, "_chain_flags", lambda v, t, complete: (int(v > 0 and complete), int(t > 0))):
            yield
        return
    if mutation == "reliability-html-label-unescaped":
        with patch.object(reliability, "esc", lambda value: "" if value is None else str(value)):
            yield
        return
    assert mutation == "reliability-symlink-followed"
    with patch.object(reliability, "_contained", lambda path, root: True):
        yield


def selects(seed: int) -> bool:
    return seed in SEEDS or seed % _HUNT_STRIDE == 0


def replay(run: Checks, seed: int, root: Path, mutation: str | None = None) -> None:
    assert mutation is None or mutation in MUTATIONS
    root.mkdir(parents=True, exist_ok=True)
    rng = Random(seed ^ 0x9E11AB1E)
    t0 = 1_800_000_000.0 + float(seed % 1000)
    plan = _pace_plan(rng)
    output = root / "pace/output"
    _write_pace(output, plan, t0)
    truth = _build_rfc(root, rng, t0 + 100_000)
    with _inject(mutation):
        _check_orientation(run, rng)
        _check_pace(run, output, plan, root / "pace.html")
        _check_rfc(run, truth, root / "rfc.html")
        _check_hostile_section(run)


def run(seed: int, mutation: str | None = None) -> list[str]:
    recorder = _Recorder()
    with TemporaryDirectory(prefix="campaign-sim-reliability-") as directory:
        replay(recorder, seed, Path(directory), mutation)
    assert recorder.checks > 0
    return sorted({invariant for _, invariant, _ in recorder.failures})
