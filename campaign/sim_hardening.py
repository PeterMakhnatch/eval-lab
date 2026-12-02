from __future__ import annotations

import copy
import json
import os
import re
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from campaign import (
    evidence,
    fill,
    keyenv,
    ledger,
    matrix,
    plan,
    scorecard,
    spend,
    spend_types,
    system,
)
from campaign._scorecard_metrics import _proxy_usage
from campaign.plan import Plan
from campaign.sim_fixture import toml_text
from campaign.sim_spend import Checks


class _CaptureSpy:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], float, int, bool]] = []

    def capture(
        self, argv: list[str], timeout: float, owner: int, *, scrub_keys: bool = False
    ) -> tuple[int | None, str]:
        self.calls.append((argv, timeout, owner, scrub_keys))
        return 0, ""


def _ledger_rejected(path: Path) -> bool:
    try:
        ledger.entries(path, "c")
    except ledger.LedgerError:
        return True
    return False


def _hostile_file(path: Path, target: Path, kind: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "escape":
        path.symlink_to(target)
    elif kind == "dangling":
        path.symlink_to(target.with_name("missing"))
    elif kind == "directory":
        path.mkdir()
    else:
        assert kind == "fifo"
        os.mkfifo(path)


def _check_plan_and_matrix(run: Checks, root: Path, base_plan: Plan) -> None:
    run.step = "hardening/plan-matrix-poisoning"
    data = tomllib.loads(base_plan.path.read_bytes().decode("utf-8"))
    mutations = (
        ("bool-cap", lambda d: d.update(max_trials_at_once=True)),
        ("bool-attempts", lambda d: d["arms"][0].update(attempts=True)),
        ("bool-seats", lambda d: d["money"].update(expected_seats=True)),
        ("negative-budget", lambda d: d["arms"][0].update(reserve_usd=-1)),
        ("nan-budget", lambda d: d["money"].update(floor_usd=float("nan"))),
        ("inf-budget", lambda d: d["money"].update(cap_usd=float("inf"))),
        ("duplicate-arm", lambda d: d["arms"].append(dict(d["arms"][0]))),
        ("escaping-path", lambda d: d.update(output_root="../escape")),
        ("non-dict-command", lambda d: d.update(command="hostile")),
    )
    rejected = []
    for name, mutate in mutations:
        changed = copy.deepcopy(data)
        mutate(changed)
        try:
            plan.parse(toml_text(changed).encode(), root / "poison.toml")
        except plan.PlanError:
            rejected.append(name)
    raw_ok = True
    for raw in (b'"not a TOML table"', b"\xff"):
        try:
            plan.parse(raw, root / "poison.toml")
        except plan.PlanError:
            continue
        raw_ok = False
    run.check(raw_ok and len(rejected) == len(mutations), "plan-poisons-rejected", repr(rejected))
    config = matrix.MatrixConfig(
        family="hardening", task_dir=root / "tasks", model="oracle", k_seats=2,
        max_turns_per_seat=4, output_root=root / "matrix-out", state_root=root / "matrix-state",
        ledger=root / "matrix-ledger.jsonl", harbor=root / "harbor", cwd=root,
    )
    configs = (
        replace(config, k_seats=True), replace(config, max_turns_per_seat=True),
        replace(config, seed=True), replace(config, attempts=True), replace(config, concurrency=True),
        replace(config, budget_usd=True), replace(config, budget_usd=-1.0),
        replace(config, budget_usd=float("nan")), replace(config, budget_usd=float("inf")),
        replace(config, task_dir=Path("../escape")),
    )
    matrix_rejected = 0
    for candidate in configs:
        try:
            matrix.build_matrix(candidate)
        except matrix.MatrixError:
            matrix_rejected += 1
    spec = matrix.build_matrix(config)
    duplicate = replace(spec.arms[0], name=spec.arms[1].name)
    try:
        matrix.validate_matrix_arms((duplicate, *spec.arms[1:]))
    except matrix.MatrixError:
        matrix_rejected += 1
    json_rejected = 0
    for index, text in enumerate(("[]", "true", "null", '"text"')):
        path = root / f"matrix-{index}.json"
        path.write_text(text, encoding="utf-8")
        try:
            matrix.read_matrix(path)
        except matrix.MatrixError:
            json_rejected += 1
    ok = matrix_rejected == len(configs) + 1 and json_rejected == 4
    run.check(ok, "matrix-poisons-rejected", f"configs={matrix_rejected}, json={json_rejected}")


def _check_ledger_and_evidence(run: Checks, root: Path) -> None:
    run.step = "hardening/ledger-evidence"
    huge = 10**400
    deep = "[" * 20_000 + "]" * 20_000
    run.check(ledger._amount(huge) == 0.0 and ledger._number(huge) is None,
              "ledger-overflow-guarded", "huge int returns default")
    run.check(evidence.finite(huge) is None, "evidence-finite-overflow-guarded", "huge int returns None")
    trial = root / "ev-trial"
    (trial / "verifier").mkdir(parents=True)
    (trial / "verifier" / "reward.json").write_text(f'{{"reward": {huge}}}', encoding="utf-8")
    run.check(evidence.reward(trial) is None, "evidence-reward-overflow-guarded", "huge int reward ignored")
    deep_json = root / "deep.json"
    deep_json.write_text(deep, encoding="utf-8")
    run.check(evidence.read_json(deep_json) is None, "evidence-json-recursion-guarded", "deep JSON returns None")
    bad_ledger = root / "deep-ledger.jsonl"
    bad_ledger.write_text(deep + "\n", encoding="utf-8")
    run.check(_ledger_rejected(bad_ledger), "ledger-recursion-raises-ledger-error", "deep JSON raises LedgerError")


def _check_corrupt_files(run: Checks, root: Path) -> None:
    run.step = "hardening/ledger-evidence-corruption"
    outside = root / "outside-corruption"
    outside.mkdir(parents=True)
    (outside / "data.json").write_text('{"reward": 1.0, "trial_name": "task__outside"}', encoding="utf-8")
    (outside / "ledger.jsonl").write_text(
        '{"campaign":"c","event":"reserve","arm":"a","reserved_usd":9}\n', encoding="utf-8"
    )
    kinds = ("escape", "dangling", "directory", "fifo")
    for kind in kinds:
        _hostile_file(root / f"ledger-{kind}.jsonl", outside / "ledger.jsonl", kind)
        _hostile_file(root / f"reward-{kind}" / "verifier" / "reward.json", outside / "data.json", kind)
        _hostile_file(root / f"result-{kind}" / "result.json", outside / "data.json", kind)
    files_ok = all(_ledger_rejected(root / f"ledger-{kind}.jsonl") for kind in kinds)
    files_ok &= all(evidence.reward(root / f"reward-{kind}") is None for kind in kinds)
    files_ok &= all(evidence.read_json(root / f"result-{kind}" / "result.json") is None for kind in kinds)
    run.check(files_ok, "hostile-file-types-fail-closed", repr(kinds))
    truncated = root / "truncated.jsonl"
    truncated.write_text('{"campaign":"c"', encoding="utf-8")
    invalid = root / "invalid-utf8.jsonl"
    invalid.write_bytes(b'{"campaign":"c","event":"reserve","arm":"a\xff","reserved_usd":9}\n')
    invalid_json = root / "invalid-utf8.json"
    invalid_json.write_bytes(b'{"reward":1}\xff')
    malformed = _ledger_rejected(truncated) and _ledger_rejected(invalid) and evidence.read_json(invalid_json) is None
    run.check(malformed, "truncated-and-invalid-utf8-rejected", "ledger and JSON readers fail closed")
    bool_root = root / "bool-evidence"
    rewards = []
    for value in (True, False):
        name = str(value).lower()
        trial = bool_root / f"task__{name}"
        (trial / "verifier").mkdir(parents=True)
        (trial / "verifier" / "reward.json").write_text(json.dumps({"reward": value}), encoding="utf-8")
        (trial / "result.json").write_text(json.dumps({
            "trial_name": trial.name, "agent_result": {"cost_usd": value},
            "agent_info": {"model_info": {"name": "openrouter/model"}},
        }), encoding="utf-8")
        rewards.append(evidence.reward(trial))
    cost = evidence.scan_cost([bool_root])
    bool_ok = rewards == [None, None] and cost.recorded_usd == 0.0
    bool_ok &= cost.trials == 2 and cost.seats_without_cost == 2 and cost.unknown_trials == 2
    run.check(bool_ok, "bool-rewards-and-costs-are-unknown", repr(cost))


def _check_scorecard_containment(run: Checks) -> None:
    run.step = "hardening/scorecard-report-containment"
    attacks = (
        "<script>alert(1)</script>", "</script><script>alert(2)</script>",
        '\"><img src=x onerror=alert(3)>', "'&<>`\"", "bad-\x00-\x1b-\u2028-\u2029",
    )
    hostile = "|".join(attacks)
    report = {
        "schema": hostile,
        "arms": [{
            "arm": hostile, "role": "S1", "validity": {}, "tokens": {}, "guard": {},
            "agent_system_trials": [{
                "trial": hostile, "task": hostile, "system": hostile, "agent_count": 1,
                "recognized_events": 0, "services": {}, "grades": [], "reward": 0.0,
            }],
        }],
        "comparisons": {},
        "verdict": {"code": hostile, "text": hostile, "reasons": [hostile]},
    }
    document = scorecard.render_scorecard_html(report)
    meta = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', document)
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", document, flags=re.S | re.I)
    executable = [(attrs, body) for attrs, body in scripts if "application/json" not in attrs.lower()]
    blobs = [body for attrs, body in scripts if "application/json" in attrs.lower()]
    assert meta is not None and len(executable) == 1 and len(blobs) == 1
    csp, (attrs, script), blob = meta.group(1), executable[0], blobs[0]
    directive = csp.split("script-src", 1)[1].split(";", 1)[0] if "script-src" in csp else ""
    csp_ok = "default-src 'none'" in csp and f"script-src 'sha256-{scorecard._JS_SHA256}'" in csp
    csp_ok &= "'unsafe-inline'" not in directive and "src=" not in attrs.lower() and script == scorecard._JS
    csp_ok &= json.loads(blob) == report and not any(char in blob for char in "<>&")
    run.check(csp_ok, "scorecard-report-csp-and-json-contained", csp)
    escaped = all(attack not in document for attack in attacks)
    escaped &= "&lt;script&gt;" in document and "&lt;img" in document and "&quot;&gt;" in document
    escaped &= not any(char in document for char in ("\x00", "\x1b", "\u2028", "\u2029"))
    run.check(escaped, "scorecard-report-hostile-labels-escaped", f"html chars {len(document)}")


def _check_spend_edges(run: Checks, root: Path) -> None:
    run.step = "hardening/spend-edges"
    amt_ok = (
        spend_types.amount(Decimal("0E-31")) == Decimal(0)
        and spend_types.amount(Decimal("1E-31")) is None
        and spend_types.amount(10**400) is None
    )
    bad_amounts = (-1, True, False, float("nan"), float("inf"), Decimal("1e10000"))
    amt_ok &= all(spend_types.amount(value) is None for value in bad_amounts)
    run.check(amt_ok, "spend-amount-zero-exponent", "invalid, bool, negative, and overflow amounts return None")
    calls = root / "calls-0001.jsonl"
    calls.write_text(
        json.dumps({"ts": "0001-01-01T00:00:00Z", "usd": 1.25, "model": "m", "provider": "openrouter"}) + "\n",
        encoding="utf-8",
    )
    roots = root / "roots-0001.toml"
    roots.write_text(
        toml_text({"roots": [{
            "label": "early", "kind": "call-log", "path": calls.name,
            "time_field": "ts", "usd_field": "usd", "model_field": "model", "provider_field": "provider",
        }]}),
        encoding="utf-8",
    )
    res = spend.report(roots, as_of=datetime(2026, 11, 24, 15, tzinfo=UTC))
    rendered = spend.text(res)
    et_dates = [row["date"] for row in res["days"]["ET"]]
    yr_ok = et_dates == ["0001-01-01"] and "0001-01-01T00:00:00+00:00" in rendered
    run.check(yr_ok, "spend-year-0001-et-guarded", f"et_dates={et_dates}")


def _check_time_boundaries(run: Checks, root: Path) -> None:
    run.step = "hardening/spend-et-utc-boundaries"
    stamps = (
        ("2026-11-24T04:59:59Z", "2026-11-23"), ("2026-11-24T05:00:00Z", "2026-11-24"),
        ("2026-07-01T03:59:59Z", "2026-06-30"), ("2026-07-01T04:00:00Z", "2026-07-01"),
    )
    calls = root / "boundary-calls.jsonl"
    calls.write_text("".join(json.dumps({
        "ts": text, "usd": 1, "model": "m", "provider": "openrouter",
    }) + "\n" for text, _ in stamps), encoding="utf-8")
    roots = root / "boundary-roots.toml"
    roots.write_text(toml_text({"roots": [{
        "label": "boundaries", "kind": "call-log", "path": calls.name, "time_field": "ts",
        "usd_field": "usd", "model_field": "model", "provider_field": "provider",
    }]}), encoding="utf-8")
    res = spend.report(roots, as_of=datetime(2026, 12, 1, tzinfo=UTC))
    et_dates = sorted(row["date"] for row in res["days"]["ET"])
    utc_dates = sorted(row["date"] for row in res["days"]["UTC"])
    expected = sorted(day for _, day in stamps)
    naive = spend_types.stamp("2026-11-24T00:00:00")
    offset = spend_types.stamp("2026-11-23T19:00:00-05:00")
    ok = et_dates == expected and utc_dates == ["2026-07-01", "2026-11-24"]
    ok &= naive == offset == datetime(2026, 11, 24, tzinfo=UTC)
    run.check(ok, "spend-et-utc-day-boundaries", repr({"ET": et_dates, "UTC": utc_dates}))


def _check_harbor_symlinks(run: Checks, root: Path) -> None:
    run.step = "hardening/harbor-symlinks"
    out = root / "outside"
    out.mkdir(parents=True)
    (out / "trajectory.json").write_text(json.dumps({"final_metrics": {"total_cost_usd": 9.99}}), encoding="utf-8")
    hroot = root / "harbor"
    for name, body in (
        ("task__a", {"id": "a", "trial_name": "task__a", "started_at": "2026-11-24T00:00:00Z"}),
        ("task__b", {"id": "b", "trial_name": "task__b", "started_at": "2026-11-24T00:00:00Z",
                     "seat_results": [{"seat": "p1"}]}),
        ("task__c", {"id": "c", "trial_name": "task__c", "started_at": "2026-11-24T00:00:00Z"}),
    ):
        (hroot / name).mkdir(parents=True)
        (hroot / name / "result.json").write_text(json.dumps(body), encoding="utf-8")
    (hroot / "task__a" / "agent").symlink_to(out)
    (hroot / "task__b" / "seats" / "p1").mkdir(parents=True)
    (hroot / "task__b" / "seats" / "p1" / "agent").symlink_to(out)
    (hroot / "task__c" / "agent").mkdir(parents=True)
    (hroot / "task__c" / "agent" / "trajectory.json").symlink_to(out / "trajectory.json")
    roots = root / "roots-sym.toml"
    roots.write_text(toml_text({"roots": [{"label": "h", "kind": "harbor-trials", "path": hroot.name}]}), encoding="utf-8")
    res = spend.report(roots, as_of=datetime(2026, 11, 24, 15, tzinfo=UTC))
    sym_ok = (
        res["total"]["routes"]["openrouter"] == {}
        and res["total"]["routes"]["direct"] == {}
        and res["total"]["routes"]["unknown"] == {}
        and len(res["problems"]) == 3
        and all("symlinked path" in item for item in res["problems"])
    )
    run.check(sym_ok, "spend-harbor-rejects-symlinks", repr(res["problems"]))


def _check_harbor_containment(run: Checks, root: Path) -> None:
    run.step = "hardening/spend-harbor-containment"
    hroot = root / "harbor-amounts"
    amounts = (-1, True, False, 10**400)
    for index, value in enumerate(amounts):
        trial = hroot / f"task__amount-{index}"
        trial.mkdir(parents=True)
        (trial / "result.json").write_text(json.dumps({
            "id": f"amount-{index}", "trial_name": trial.name, "started_at": "2026-11-24T00:00:00Z",
            "agent_result": {"cost_usd": value},
            "agent_info": {"model_info": {"name": "openrouter/model", "provider": "openrouter"}},
        }), encoding="utf-8")
    outside = root / "outside-seats"
    (outside / "p1" / "agent").mkdir(parents=True)
    (outside / "p1" / "agent" / "trajectory.json").write_text(
        '{"final_metrics":{"total_cost_usd":8.88}}', encoding="utf-8"
    )
    linked = hroot / "task__linked-seats"
    linked.mkdir()
    (linked / "result.json").write_text(json.dumps({
        "id": "linked-seats", "trial_name": linked.name, "started_at": "2026-11-24T00:00:00Z",
        "seat_results": [{
            "seat": "p1", "agent_execution": {},
            "agent_info": {"model_info": {"name": "openrouter/model"}},
        }],
    }), encoding="utf-8")
    (linked / "seats").symlink_to(outside, target_is_directory=True)
    roots = root / "harbor-amount-roots.toml"
    roots.write_text(toml_text({"roots": [{"label": "h", "kind": "harbor-trials", "path": hroot.name}]}), encoding="utf-8")
    res = spend.report(roots, as_of=datetime(2026, 11, 24, 15, tzinfo=UTC))
    routes_empty = all(res["total"]["routes"][route] == {} for route in ("openrouter", "direct", "unknown"))
    problems = " ".join(res["problems"])
    ok = routes_empty and res["model_use_without_cost_trials"] == len(amounts) + 1
    ok &= problems.count("malformed cost_usd") == len(amounts) and "symlinked path" in problems
    run.check(ok, "harbor-invalid-usd-and-seats-symlink-contained", repr(res["problems"]))
    proxy_trial = root / "proxy-trial"
    (proxy_trial / "agent").mkdir(parents=True)
    proxy_outside = root / "outside-proxy.jsonl"
    proxy_outside.write_text('{"prompt_tokens":100,"completion_tokens":20,"usd":1.0}\n', encoding="utf-8")
    (proxy_trial / "agent" / "proxy-usage.jsonl").symlink_to(proxy_outside)
    bundle: Any = SimpleNamespace(path=proxy_trial, ecosystem="bespoke")
    run.check(_proxy_usage(bundle) is None, "scorecard-proxy-usage-symlink-contained", "escaping proxy usage ignored")


def _check_fill_scrub_keys(run: Checks, root: Path, base_plan: Plan) -> None:
    run.step = "hardening/fill-scrub-keys"
    arm_dir = root / "fill-arm"
    arm_dir.mkdir(parents=True)
    spy: Any = _CaptureSpy()
    keyed = replace(
        base_plan, key_env="OPENROUTER_KEY_MUSTER", detector=("fake-detector", "{arm_dir}"),
        detector_timeout_seconds=10.0,
    )
    unkeyed = replace(
        base_plan, key_env=None, detector=("fake-detector", "{arm_dir}"),
        detector_timeout_seconds=10.0,
    )
    fill.run_detector(spy, keyed, arm_dir, 1001)
    fill.run_detector(spy, unkeyed, arm_dir, 1001)
    seen_envs: list[dict[str, str] | None] = []

    def fake_run(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        seen_envs.append(kwargs.get("env"))
        return SimpleNamespace(returncode=0, stdout=b"")

    real = system.RealSystem()
    fake_env = {keyenv.API_KEY: "sk-or-v1-secret", "OPENROUTER_KEY_MUSTER": "sk-or-v1-other", "KEEP": "ok"}
    with patch.dict(os.environ, fake_env, clear=True), patch.object(system.subprocess, "run", fake_run):
        fill.run_detector(real, keyed, arm_dir, 1001)
    env_scrubbed = (
        len(seen_envs) == 1
        and seen_envs[0] is not None
        and keyenv.API_KEY not in seen_envs[0]
        and "OPENROUTER_KEY_MUSTER" not in seen_envs[0]
        and seen_envs[0].get("KEEP") == "ok"
    )
    flags_ok = len(spy.calls) == 2 and spy.calls[0][3] is True and spy.calls[1][3] is False and env_scrubbed
    run.check(flags_ok, "fill-detector-scrubs-keys", f"calls={spy.calls}, seen_envs={seen_envs}")


def replay(run: Checks, root: Path, base_plan: Plan) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _check_plan_and_matrix(run, root, base_plan)
    _check_ledger_and_evidence(run, root)
    _check_corrupt_files(run, root)
    _check_scorecard_containment(run)
    _check_spend_edges(run, root)
    _check_time_boundaries(run, root)
    _check_harbor_symlinks(run, root)
    _check_harbor_containment(run, root)
    _check_fill_scrub_keys(run, root, base_plan)
