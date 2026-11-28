from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from campaign import evidence, fill, keyenv, ledger, spend, spend_types, system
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
    raised = False
    try:
        ledger.entries(bad_ledger, "c")
    except ledger.LedgerError:
        raised = True
    run.check(raised, "ledger-recursion-raises-ledger-error", "deep JSON raises LedgerError")


def _check_spend_edges(run: Checks, root: Path) -> None:
    run.step = "hardening/spend-edges"
    amt_ok = (
        spend_types.amount(Decimal("0E-31")) == Decimal(0)
        and spend_types.amount(Decimal("1E-31")) is None
        and spend_types.amount(10**400) is None
    )
    run.check(amt_ok, "spend-amount-zero-exponent", "Decimal('0E-31') returns Decimal(0)")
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
    _check_ledger_and_evidence(run, root)
    _check_spend_edges(run, root)
    _check_harbor_symlinks(run, root)
    _check_fill_scrub_keys(run, root, base_plan)
