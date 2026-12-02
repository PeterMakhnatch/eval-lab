from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any

from campaign import cli, scorecard
from campaign.sim_scorecard_fixture import build_rfc_matrix
from campaign.sim_spend import Checks
from seatcore.chain import canonical_json
from worldwatch.sim_fixture import encode_jsonl, write_olam_trial

_CANARY = "_CANARY_SECRET"
_ATTACK = '</script><img>&'
_LABEL_ATTACK = '<img>&"'
_RFC_ARMS = ("solo", "silent", "team", "team-guard", "no-turns", "worker-usage")
_ARMS = ("solo-x3", "indep-3", "team-3", "team-3-guard")
_REWARDS = {
    "solo-x3": (0.0, 1.0, 0.0),
    "indep-3": (0.0, 1.0, 0.0),
    "team-3": (1.0, 1.0, 0.0),
    "team-3-guard": (1.0, 1.0, 1.0),
}
_COSTS = {"solo-x3": 0.10, "indep-3": 0.04, "team-3": 0.05, "team-3-guard": 0.05}


def _events(t0: float, seats: tuple[str, ...], *, coordination: bool, canary: bool) -> list[dict[str, Any]]:
    rows = []
    for index, seat in enumerate(seats):
        rows.append({
            "t": t0 + index + 1.0, "seat": seat, "kind": "open", "method": "POST",
            "status": 200, "ok": True, "request": {"box": index + 1},
            "response": {"box": index + 1, "flag": True, "secret": _CANARY if canary and index == 0 else "redacted"},
        })
    if coordination:
        rows.append({
            "t": t0 + 5.0, "seat": seats[-1], "kind": "open", "method": "POST", "status": 200,
            "ok": True, "request": {"box": 1}, "response": {"box": 1, "flag": True},
        })
        for index in range(2):
            rows.append({
                "t": t0 + 6.0 + index, "seat": seats[0], "kind": "guard_unread_block",
                "method": "POST", "status": 409, "ok": False, "request": {"target": "shared"},
                "response": {"error": "unread"},
            })
        for index in range(3):
            rows.append({
                "t": t0 + 8.0 + index, "seat": seats[-1], "kind": "guard_claim_denied",
                "method": "POST", "status": 409, "ok": False, "request": {"target": "shared"},
                "response": {"error": "denied"},
            })
    rows.append({
        "t": t0 + 20.0, "seat": None, "kind": "admin.close", "method": "POST",
        "status": 200, "ok": True, "request": {}, "response": {"closed": True},
    })
    return rows


def _trial(
    path: Path, name: str, reward: float | None, seats: tuple[str, ...], cost: float, t0: float,
    *, coordination: bool = False, canary: bool = False, stalled: bool = False, invalid: bool = False,
) -> None:
    write_olam_trial(
        path, trial_name=name, seats=seats,
        events=_events(t0, seats, coordination=coordination, canary=canary), reward=reward,
        reward_valid=not invalid, cost_per_seat=cost, t0=t0, duration_s=600.0 if stalled else 60.0,
        stalled_seat=seats[0] if stalled else None,
    )


def _tamper(path: Path) -> None:
    event_path = path / "verifier/events.jsonl"
    rows = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    assert 1 <= len(rows) <= 32
    rows[0]["response"]["tampered"] = True
    event_path.write_bytes(encode_jsonl(rows))


def _batch_blind(path: Path) -> None:
    trajectory = path / "seats/p1/agent/trajectory.json"
    doc = json.loads(trajectory.read_text(encoding="utf-8"))
    step = doc["steps"][0]
    step["tool_calls"].append({"tool_call_id": "batch-2", "function_name": "bash", "arguments": {"cmd": "echo two"}})
    step["observation"]["results"].append({"source_call_id": "batch-2", "content": "ok", "is_error": False})
    trajectory.write_text(json.dumps(doc), encoding="utf-8")


def _build_matrix(root: Path, seed: int) -> Path:
    output = root / "matrix/output"
    t0 = 1_770_000_000.0 + float(seed % 1000)
    for arm_index, arm in enumerate(_ARMS):
        seats = ("p1",) if arm == "solo-x3" else ("p1", "p2", "p3")
        for index, reward in enumerate(_REWARDS[arm]):
            path = output / arm / f"pace__matched__i{index + 1:02d}"
            _trial(
                path, path.name, reward, seats, _COSTS[arm], t0 + arm_index * 1000 + index * 100,
                coordination=arm == "team-3" and index == 0, canary=index == 0,
            )
        if arm == "team-3":
            _batch_blind(output / arm / "pace__matched__i01")
    solo = output / "solo-x3"
    _trial(solo / "pace__matched__i04", "pace__matched__i04", None, ("p1",), 0.10, t0 + 4000, stalled=True)
    indep = output / "indep-3"
    seats = ("p1", "p2", "p3")
    _trial(indep / "pace__matched__i04", "pace__matched__i04", 0.0, seats, 0.04, t0 + 4100, invalid=True)
    _trial(indep / "pace__matched__i05", "pace__matched__i05", 1e12, seats, 0.04, t0 + 4200)
    team = output / "team-3"
    _trial(team / "pace__matched__i04", "pace__matched__i04", None, seats, 0.05, t0 + 4300)
    _tamper(team / "pace__matched__i04")
    (root / "matrix/decoy").mkdir(parents=True, exist_ok=True)
    return output


def _specs(output: Path, *, attack: bool = False) -> list[str]:
    names = list(_ARMS)
    if attack:
        names[2] += _ATTACK
    assert len(names) == 4
    return [f"{name}={output / arm}" for name, arm in zip(names, _ARMS, strict=True)]


def _arm(report: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [arm for arm in report["arms"] if arm["arm"] == name]
    assert len(matches) == 1
    return matches[0]


def _check_discovery(run: Checks, matrix: dict[str, Any], explicit: dict[str, Any]) -> None:
    fields = ("arms", "comparisons", "verdict", "triad", "passed")
    same = all(matrix[field] == explicit[field] for field in fields)
    run.step = "scorecard/discovery"
    run.check(same and matrix["root"] is not None and explicit["root"] is None,
              "scorecard-root-output-matches-explicit-arms", repr({key: matrix[key] for key in fields}))
    run.check(matrix["schema"] == "campaign-pace-scorecard/v1" and matrix["command"] == "scorecard",
              "scorecard-schema", repr({key: matrix.get(key) for key in ("schema", "command")}))


def _check_validity(run: Checks, report: dict[str, Any]) -> None:
    expected = {
        "solo-x3": (4, 3, 1, 1, 0), "indep-3": (5, 3, 2, 0, 2),
        "team-3": (4, 3, 1, 0, 0), "team-3-guard": (3, 3, 0, 0, 0),
    }
    observed = {}
    for name in expected:
        validity = _arm(report, name)["validity"]
        observed[name] = tuple(validity[key] for key in ("total", "valid", "unmeasured", "stalled", "invalid_reward"))
    run.step = "scorecard/validity"
    run.check(observed == expected, "scorecard-validity-exclusions", repr(observed))
    rewards = {name: _arm(report, name)["mean_valid_reward"] for name in _ARMS}
    run.check(rewards == {"solo-x3": 0.333333, "indep-3": 0.333333, "team-3": 0.666667, "team-3-guard": 1.0},
              "scorecard-unmeasured-not-zero", repr(rewards))


def _check_metrics(run: Checks, report: dict[str, Any]) -> None:
    tokens = {name: _arm(report, name)["tokens"] for name in _ARMS}
    solo = {"mean_input": 400, "mean_output": 60, "mean_total": 460}
    team = {"mean_input": 1200, "mean_output": 180, "mean_total": 1380}
    expected = {"solo-x3": solo, "indep-3": team, "team-3": team, "team-3-guard": team}
    run.step = "scorecard/metrics"
    run.check(tokens == expected, "scorecard-input-output-total-tokens", repr(tokens))
    pair = report["comparisons"]["Sk_vs_S1"]
    metrics_ok = pair["cost_delta_usd"] == 0.05 and pair["reward_per_usd_delta"] == 1.111111
    metrics_ok &= _arm(report, "solo-x3")["mean_cost_usd"] == 0.1
    metrics_ok &= _arm(report, "team-3")["mean_cost_usd"] == 0.15
    efficiency = {name: _arm(report, name)["reward_per_usd"] for name in _ARMS}
    metrics_ok &= efficiency == {"solo-x3": 3.333333, "indep-3": 2.777778, "team-3": 4.444444, "team-3-guard": 6.666667}
    run.check(metrics_ok, "scorecard-cost-and-reward-per-usd", repr({"pair": pair, "efficiency": efficiency}))
    expected_efficiency = {
        "solo-x3": (2.0, 0.615385, 72.463768), "indep-3": (6.0, 6.0, 24.154589),
        "team-3": (6.0, 6.0, 48.309179), "team-3-guard": (6.0, 6.0, 72.463768),
    }
    observed_efficiency = {
        name: tuple(_arm(report, name)[key] for key in ("mean_turns", "turns_per_minute", "reward_per_100k_tokens"))
        for name in _ARMS
    }
    legacy_ok = observed_efficiency == expected_efficiency
    legacy_ok &= all(_arm(report, name)["recognized_system_events"] is None for name in _ARMS)
    legacy_ok &= all(_arm(report, name)["agent_system_trials"] == [] for name in _ARMS)
    run.check(legacy_ok, "scorecard-legacy-efficiency-and-rfc-empty-state", repr(observed_efficiency))


def _check_comparisons(run: Checks, report: dict[str, Any]) -> None:
    pair = report["comparisons"]["Sk_vs_S1"]
    orientation = pair["arm_a"] == "team-3" and pair["arm_b"] == "solo-x3" and pair["n_paired"] == 3
    discordance = (pair["wins"], pair["losses"], pair["win_rate"], pair["loss_rate"], pair["net_win_rate"])
    run.step = "scorecard/comparisons"
    run.check(orientation and discordance == (1, 0, 0.333333, 0.0, 0.333333),
              "scorecard-role-orientation-and-discordance", repr(pair))
    guard = report["comparisons"]["Sk_guard_vs_Sk"]
    guard_ok = guard["arm_a"] == "team-3-guard" and guard["arm_b"] == "team-3"
    guard_ok &= (guard["wins"], guard["losses"], guard["reward_delta"]) == (1, 0, 0.333333)
    run.check(guard_ok, "scorecard-guard-contrast-orientation", repr(guard))


def _check_guard(run: Checks, report: dict[str, Any]) -> None:
    team = _arm(report, "team-3")["guard"]
    guard = _arm(report, "team-3-guard")["guard"]
    counts = (team["unread_blocks"], team["claim_lock_rejections"], team["dup_unseen"], team["batch_blind_act"])
    chain = (team["hash_chain_verified"], team["hash_chain_tampered"], team["hash_chain_verification_rate"])
    run.step = "scorecard/guard"
    run.check(counts == (2, 3, 1, 1), "scorecard-guard-and-detector-counts", repr(team))
    run.check(chain == (3, 1, 0.75), "scorecard-tampered-chain-excluded", repr(team))
    run.check(all(guard[key] == 0 for key in ("unread_blocks", "claim_lock_rejections", "dup_unseen", "batch_blind_act")),
              "scorecard-guard-coordination-clean", repr(guard))
    run.check(report["verdict"]["code"] == "guard_eliminated_coordination_failure",
              "scorecard-guard-verdict", repr(report["verdict"]))


def _html_parts(document: str) -> tuple[str, str, str, str]:
    meta = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', document)
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", document, flags=re.S | re.I)
    executable = [(attrs, body) for attrs, body in scripts if "application/json" not in attrs.lower()]
    blobs = [body for attrs, body in scripts if "application/json" in attrs.lower()]
    assert len(executable) == 1 and len(blobs) == 1 and meta is not None
    return meta.group(1), executable[0][0], executable[0][1], blobs[0]


def _check_html(run: Checks, document: str, report: dict[str, Any]) -> None:
    csp, attrs, script, blob = _html_parts(document)
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
    script_directive = csp.split("script-src", 1)[1].split(";", 1)[0] if "script-src" in csp else ""
    csp_ok = "default-src 'none'" in csp and "style-src 'unsafe-inline'" in csp
    csp_ok &= f"script-src 'sha256-{digest}'" in csp and "'unsafe-inline'" not in script_directive
    csp_ok &= "src=" not in attrs.lower() and "http://" not in document and "https://" not in document
    run.step = "scorecard/html"
    run.check(csp_ok, "scorecard-offline-csp-exact-script-sha256", csp)
    blob_ok = not any(char in blob for char in "<>&") and json.loads(blob) == report
    blob_ok &= "\\u003c/script\\u003e" in blob and "\\u003e" in blob and "\\u0026" in blob
    run.check(blob_ok, "scorecard-json-application-blob-escaping", f"blob chars {len(blob)}")
    run.check(_ATTACK not in document and "&lt;/script&gt;" in document and "<img" not in document,
              "scorecard-dynamic-label-escaping", f"html chars {len(document)}")
    run.check(_CANARY not in document and _CANARY not in canonical_json(report),
              "scorecard-canary-never-emitted", f"html chars {len(document)}")


def _check_determinism(run: Checks, output: Path, html_path: Path, first: dict[str, Any], first_html: bytes) -> None:
    second = scorecard.run_scorecard(arm_specs=_specs(output, attack=True), html_path=html_path)
    first_json = canonical_json(first).encode("utf-8")
    second_json = canonical_json(second).encode("utf-8")
    second_html = html_path.read_bytes()
    json_equal = first_json == second_json
    html_equal = first_html == second_html
    json_digests = (hashlib.sha256(first_json).hexdigest(), hashlib.sha256(second_json).hexdigest())
    html_digests = (hashlib.sha256(first_html).hexdigest(), hashlib.sha256(second_html).hexdigest())
    run.step = "scorecard/determinism"
    run.check(json_equal and json_digests[0] == json_digests[1], "scorecard-canonical-json-sha256-deterministic", repr(json_digests))
    run.check(html_equal and html_digests[0] == html_digests[1], "scorecard-html-byte-identical", repr(html_digests))


def _check_other_verdicts(run: Checks, output: Path, root: Path, t0: float) -> None:
    solo = f"S1={output / 'solo-x3'}"
    team = f"Sk={output / 'team-3'}"
    positive = scorecard.run_scorecard(arm_specs=[solo, team])
    tied = scorecard.run_scorecard(arm_specs=[solo, f"Sk={output / 'solo-x3'}"])
    for arm in ("solo-x3", "team-3"):
        seats = ("p1",) if arm == "solo-x3" else ("p1", "p2", "p3")
        path = root / "insufficient" / arm / "pace__matched__i01"
        _trial(path, path.name, None, seats, 0.01, t0, invalid=True)
    insufficient = scorecard.run_scorecard(arm_specs=[
        f"S1={root / 'insufficient/solo-x3'}", f"Sk={root / 'insufficient/team-3'}",
    ])
    codes = [positive["verdict"]["code"], tied["verdict"]["code"], insufficient["verdict"]["code"]]
    run.step = "scorecard/verdicts"
    run.check(codes == ["team_beats_solo_matched_budget", "no_net_gain_over_solo", "insufficient_valid_trials"],
              "scorecard-valid-verdict-codes", repr(codes))


def _rfc_specs(output: Path) -> list[str]:
    return [f"{name}={output / name}" for name in _RFC_ARMS]


def _rfc_row(
    index: int, task: str, system: str | None, agents: int,
    trace: tuple[int | None, float | None, int | None, int | None, float | None], recognized: int,
    services: dict[str, int], grades: list[dict[str, Any]], reward: float | None,
) -> dict[str, Any]:
    turns, duration, inp, out, cost = trace
    tokens = inp + out if inp is not None and out is not None else None
    return {
        "trial": f"rfc__matched__i{index:02d}", "task": task, "system": system,
        "agent_count": agents, "recognized_events": recognized, "services": services,
        "grades": grades, "reward": reward, "turns": turns, "duration_seconds": duration,
        "input_tokens": inp, "output_tokens": out, "tokens": tokens, "cost_usd": cost,
    }


def _expected_rfc_evidence() -> dict[str, list[dict[str, Any]]]:
    task, system, service = f"rfc-task{_ATTACK}", f"team-system{_ATTACK}", f"service{_LABEL_ATTACK}"
    step, worker = f"solve{_LABEL_ATTACK}", f"worker-a{_LABEL_ATTACK}"
    return {
        "team": [
            _rfc_row(1, task, system, 2, (3, 60.0, 1000, 0, 0.0), 3, {service: 2, "channels": 1}, [
                {"step": step, "worker": worker, "reward": 100.0},
                {"step": step, "worker": "worker-b", "reward": -50.0},
            ], 1.0),
            _rfc_row(2, task, system, 2, (5, 180.0, 3001, 0, 0.02), 1, {service: 1}, [
                {"step": step, "worker": worker, "reward": 0.01},
            ], 0.5),
        ],
        "team-guard": [
            _rfc_row(1, "rfc-task-guard", None, 2, (2, 60.0, 0, 0, 0.0), 2, {"board": 2}, [], 0.75),
            _rfc_row(2, "rfc-task-guard", "guard-system", 2, (4, 90.0, 0, 0, None), 2, {"board": 2}, [], 0.25),
        ],
        "solo": [
            _rfc_row(1, "rfc-task-solo", "solo-system", 1, (1, None, 0, 0, None), 1, {"board": 1}, [], 0.25),
            _rfc_row(2, "rfc-task-solo", "solo-system", 1, (3, None, None, None, None), 0, {}, [], 0.75),
            _rfc_row(3, "rfc-task-solo", "solo-system", 1, (5, None, 100, 0, None), 1, {"board": 1}, [
                {"step": "solve", "worker": "worker", "reward": 1.0},
            ], None),
        ],
        "silent": [
            _rfc_row(1, "rfc-task-silent", "silent-system", 2, (0, 30.0, None, None, None), 2, {"board": 2}, [], 0.0),
            _rfc_row(2, "rfc-task-silent", "silent-system", 2, (0, 90.0, None, None, None), 2, {"board": 2}, [], 1.0),
        ],
        "no-turns": [
            _rfc_row(1, "rfc-task-no-turns", "no-turns-system", 1, (None, 60.0, None, None, None),
                     1, {"board": 1}, [], 1.0),
        ],
        "worker-usage": [
            _rfc_row(1, "rfc-task-worker-usage", "worker-usage-system", 2, (2, 60.0, 300, 60, 0.05),
                     2, {"board": 2}, [], 1.0),
            _rfc_row(2, "rfc-task-worker-usage", "worker-usage-system", 2, (3, 120.0, 18, None, None),
                     2, {"board": 2}, [], 0.5),
        ],
    }


def _check_rfc_efficiency(run: Checks, report: dict[str, Any]) -> None:
    expected = {
        "team": (4.0, 2.0, 37.490627), "team-guard": (3.0, 2.4, None),
        "solo": (3.0, None, None), "silent": (0.0, 0.0, None), "no-turns": (None, None, None),
        "worker-usage": (2.5, 1.666667, 277.777778),
    }
    observed = {
        name: tuple(_arm(report, name)[key] for key in ("mean_turns", "turns_per_minute", "reward_per_100k_tokens"))
        for name in _RFC_ARMS
    }
    run.step = "scorecard/rfc-efficiency"
    run.check(observed == expected, "scorecard-rfc-ratio-of-sums-and-missingness", repr(observed))
    tokens = {name: _arm(report, name)["tokens"]["mean_total"] for name in _RFC_ARMS}
    costs = {
        name: (_arm(report, name)["mean_measured_cost_usd"], _arm(report, name)["total_cost_usd"])
        for name in _RFC_ARMS
    }
    rewards = {name: _arm(report, name)["mean_valid_reward"] for name in _RFC_ARMS}
    run.check(tokens == {"team": 2000.5, "team-guard": 0.0, "solo": 50.0, "silent": None,
                         "no-turns": None, "worker-usage": 360.0},
              "scorecard-rfc-known-zero-and-absent-tokens", repr(tokens))
    expected_costs = {"team": (0.01, 0.02), "team-guard": (None, None), "solo": (None, None),
                      "silent": (None, None), "no-turns": (None, None), "worker-usage": (None, None)}
    run.check(costs == expected_costs, "scorecard-rfc-zero-cost-is-not-missing", repr(costs))
    expected_rewards = {"team": 0.75, "team-guard": 0.5, "solo": 0.5, "silent": 0.5,
                        "no-turns": 1.0, "worker-usage": 0.75}
    run.check(rewards == expected_rewards, "scorecard-rfc-root-reward-not-worker-grades", repr(rewards))
    pair = report["comparisons"]["Sk_vs_S1"]
    run.check(pair["n_paired"] == 2 and pair["reward_delta"] == 0.25,
              "scorecard-rfc-matched-pairing", repr(pair))
    unobserved = _arm(report, "no-turns")
    run.check(unobserved["agent_system_trials"][0]["turns"] is None,
              "scorecard-rfc-unobservable-turns", repr(unobserved["agent_system_trials"]))
    worker_rows = _arm(report, "worker-usage")["agent_system_trials"]
    worker_usage = [tuple(row[key] for key in ("input_tokens", "output_tokens", "tokens")) for row in worker_rows]
    worker_means = _arm(report, "worker-usage")["tokens"]
    usage_ok = worker_usage == [(300, 60, 360), (18, None, None)]
    usage_ok &= worker_means == {"mean_input": 159.0, "mean_output": 60.0, "mean_total": 360.0}
    run.check(usage_ok, "scorecard-rfc-system-result-worker-usage", repr({"rows": worker_usage, "means": worker_means}))


def _check_rfc_evidence(run: Checks, report: dict[str, Any]) -> None:
    expected = _expected_rfc_evidence()
    observed = {name: _arm(report, name)["agent_system_trials"] for name in _RFC_ARMS}
    recognized = {name: _arm(report, name)["recognized_system_events"] for name in _RFC_ARMS}
    run.step = "scorecard/rfc-evidence"
    run.check(observed == expected, "scorecard-rfc-compact-trial-evidence", repr(observed))
    run.check(recognized == {"team": 4, "team-guard": 4, "solo": 2, "silent": 4, "no-turns": 1, "worker-usage": 4},
              "scorecard-rfc-recognized-events-only", repr(recognized))
    guard = _arm(report, "team-guard")
    run.check(guard["validity"]["valid"] == 2 and guard["agent_system_trials"][0]["system"] is None,
              "scorecard-rfc-implicit-bundle-valid", repr(guard["validity"]))


def _check_rfc_html(run: Checks, document: str, report: dict[str, Any]) -> None:
    _check_html(run, document, report)
    headers = ("Mean turns", "Turns / minute", "Reward / 100k tokens", "Task", "System",
               "Events by service", "Step / worker grades")
    labels_safe = _ATTACK not in document and _LABEL_ATTACK not in document and "<img" not in document
    labels_safe &= "&lt;/script&gt;&lt;img&gt;&amp;" in document and "&lt;img&gt;&amp;&quot;" in document
    run.step = "scorecard/rfc-html"
    run.check(all(header in document for header in headers) and labels_safe,
              "scorecard-rfc-efficiency-headers-and-evidence-escaping", f"html chars {len(document)}")


def _check_rfc_determinism(run: Checks, output: Path, html_path: Path, first: dict[str, Any], first_html: bytes) -> None:
    second = scorecard.run_scorecard(arm_specs=_rfc_specs(output), html_path=html_path)
    json_equal = canonical_json(first).encode("utf-8") == canonical_json(second).encode("utf-8")
    html_equal = first_html == html_path.read_bytes()
    run.step = "scorecard/rfc-determinism"
    run.check(json_equal and html_equal, "scorecard-rfc-json-html-byte-identical", repr((json_equal, html_equal)))


def _cli(run: Checks, matrix_root: Path, expected: dict[str, Any], output: Path) -> None:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        rc = cli.main(["scorecard", "--root", str(matrix_root), "--json"])
    run.step = "scorecard/cli"
    run.check(rc == 0 and stdout.getvalue() == canonical_json(expected) + "\n" and not stderr.getvalue(),
              "scorecard-cli-canonical-json", f"rc {rc}: {stdout.getvalue()!r} {stderr.getvalue()!r}")
    plain = io.StringIO()
    with contextlib.redirect_stdout(plain), contextlib.redirect_stderr(io.StringIO()):
        plain_rc = cli.main(["scorecard", *_flat_specs(output)])
    lines = plain.getvalue().splitlines()
    plain_ok = plain_rc == 0 and len(lines) == 5 and all(any(name in line for line in lines[1:]) for name in _ARMS)
    run.check(plain_ok, "scorecard-cli-plain-verdict-and-arms", repr(plain.getvalue()))
    errors = (["scorecard"], ["scorecard", "--root", str(matrix_root), "--arm", _specs(output)[0]])
    results = []
    for args in errors:
        error_out = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(error_out):
            try:
                code = cli.main(args)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
        results.append((code, "Traceback" not in error_out.getvalue()))
    run.check(results == [(3, True), (3, True)], "scorecard-cli-user-errors-exit-3", repr(results))


def _flat_specs(output: Path) -> list[str]:
    args: list[str] = []
    for spec in _specs(output):
        args.extend(("--arm", spec))
    return args


def replay(run: Checks, seed: int, root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    output = _build_matrix(root, seed)
    matrix = scorecard.run_scorecard(root=root / "matrix")
    explicit = scorecard.run_scorecard(arm_specs=_specs(output))
    _check_discovery(run, matrix, explicit)
    _check_validity(run, matrix)
    _check_metrics(run, matrix)
    _check_comparisons(run, matrix)
    _check_guard(run, matrix)
    html_path = root / "scorecard.html"
    attacked = scorecard.run_scorecard(arm_specs=_specs(output, attack=True), html_path=html_path)
    first_html = html_path.read_bytes()
    _check_html(run, first_html.decode("utf-8"), attacked)
    _check_determinism(run, output, html_path, attacked, first_html)
    _check_other_verdicts(run, output, root, 1_770_000_000.0 + float(seed % 1000))
    _cli(run, root / "matrix", matrix, output)
    rfc_output = build_rfc_matrix(root, seed, _ATTACK, _LABEL_ATTACK)
    rfc_html_path = root / "rfc-scorecard.html"
    rfc = scorecard.run_scorecard(arm_specs=_rfc_specs(rfc_output), html_path=rfc_html_path)
    rfc_html = rfc_html_path.read_bytes()
    _check_rfc_efficiency(run, rfc)
    _check_rfc_evidence(run, rfc)
    _check_rfc_html(run, rfc_html.decode("utf-8"), rfc)
    _check_rfc_determinism(run, rfc_output, rfc_html_path, rfc, rfc_html)
