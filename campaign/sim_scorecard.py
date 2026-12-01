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
from campaign.sim_spend import Checks
from seatcore.chain import canonical_json
from worldwatch.sim_fixture import encode_jsonl, write_olam_trial

_CANARY = "_CANARY_SECRET"
_ATTACK = '</script><img>&'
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
