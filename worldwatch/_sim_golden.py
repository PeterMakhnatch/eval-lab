from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from random import Random
from typing import Any

from worldwatch._io import discover_trials
from worldwatch._sim_agent_system import _strict_task, write_agent_system_trial
from worldwatch._sim_cases import SimRun
from worldwatch._sim_cooper_audit import _write_cooper_trial
from worldwatch._sim_harbor_preflight import _replace, _write_hardened_task
from worldwatch._sim_shakeout import _write_arm
from worldwatch._trial import load_trial_bundle
from worldwatch.detectors import analyze_trial_detectors
from worldwatch.model import DETECTOR_NAMES, as_list, as_map, canonical_json, parse_strict_json
from worldwatch.sim_fixture import (
    _default_olam_events,
    encode_jsonl,
    seal_chain,
    write_bespoke_trial,
    write_olam_trial,
)
from worldwatch.step_join import join_trial_steps
from worldwatch.stream import TailEngine
from worldwatch.validity import classify_trial_validity

RunCli = Callable[[list[str]], tuple[int, str, str, str]]
Builder = Callable[[Path, Random], dict[str, Path]]

_MAX_T0_JITTER_S = 10_000
_NOW = datetime.fromtimestamp(1_790_000_000.0, UTC)
_STALL_S = 60.0
_COST_CAP_USD = 5.0
_SPOOFED_USD = 9.99
_SHAKEOUT_TRIALS = 4
_ROW_TABLES = frozenset({"trials", "isolation", "strict", "shakeout"})
_OLAM_SEATS = ("p1", "p2", "p3")
_BOARD_FACINGS = ("amber-hawk", "brisk-otter")
_COOPER_ARMS = (
    ("bare-branch", "dup_unseen", "talk"),
    ("guarded-main", "talk_clean", "talk"),
    ("silent", "silent", "silent"),
    ("solo", "solo", "solo"),
)
_LEAKS = (
    "unguarded-git",
    "missing-dockerignore",
    "shared-verifier",
    "root-privileged",
    "root-sudo",
    "root-user-compose",
    "root-user-docker",
    "main-seat",
    "logs-non-sticky",
)
_AGENT_PATHS = ["agent/lead/trajectory.json", "agent/worker/trajectory.json"]
_LEGION_PATHS = ["agent/worker-a/trajectory.json", "agent/worker-b/trajectory.json"]


def _row(
    ecosystem: str,
    detectors: list[str],
    validity: str,
    events: list[int],
    seats: list[int],
    source: str,
    *,
    chain: bool | None = None,
    comms: str | None = None,
    issues: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    assert len(events) == 2 and len(seats) == 2
    return {
        "chain_ok": chain,
        "comms_mode": comms,
        "detectors": detectors,
        "ecosystem": ecosystem,
        "event_source": source,
        "events": events,
        "seat_issues": [list(issue) for issue in issues],
        "seats": seats,
        "validity": validity,
    }


def _isolation(seats: list[str], paths: list[str], errors: list[str]) -> dict[str, Any]:
    return {"bad_lines": 0, "errors": errors, "seats": seats, "trajectories": paths}


def _spec(exit_code: int, *codes: str) -> dict[str, Any]:
    assert exit_code == (1 if codes else 0) and list(codes) == sorted(set(codes))
    return {"codes": list(codes), "exit": exit_code}


_GOLDEN: dict[str, dict[str, Any]] = {
    "olam": {
        "trials": {
            "clean": _row("olam", [], "measured", [4, 3], [3, 3], "olam_world", chain=True),
            "missing-seat": _row("olam", ["silent_seat"], "missing-seat", [3, 2], [3, 3], "olam_world", chain=True, issues=(("p3", "missing-seat"),)),
            "lost-seat": _row("olam", [], "lost-seat", [4, 3], [3, 3], "olam_world", chain=True, issues=(("p2", "lost-seat"),)),
            "live": _row("olam", [], "unfinished-trial", [3, 3], [3, 3], "olam_world", chain=True),
        },
        "tripwires": [
            ["olam-live", "all-seats-silent", "critical", ""],
            ["olam-live", "silent-seat", "warn", "p1"],
            ["olam-live", "silent-seat", "warn", "p2"],
            ["olam-live", "silent-seat", "warn", "p3"],
        ],
        "validity_exit": {"clean": 0, "missing-seat": 1},
    },
    "bespoke": {
        "trials": {
            "board-clean": _row("bespoke", [], "measured", [5, 2], [2, 2], "bespoke_board"),
            "board-spoof": _row("bespoke", [], "corrupt-world-log", [5, 2], [2, 2], "bespoke_board"),
            "board-late": _row("bespoke", ["post_settlement_waste", "message_neglect_decay"], "measured", [7, 2], [2, 2], "bespoke_board"),
            "board-degenerate": _row("bespoke", [], "unfinished-trial", [3, 0], [2, 2], "bespoke_board"),
        },
        "tripwires": [
            ["", "cost-spike", "critical", ""],
            ["bespoke-late", "post-close-action", "warn", "agent-1"],
            ["bespoke-spoof", "broken-hash-chain", "critical", ""],
            ["board-degenerate", "all-seats-silent", "critical", ""],
            ["board-degenerate", "silent-seat", "warn", "agent-0"],
            ["board-degenerate", "silent-seat", "warn", "agent-1"],
        ],
    },
    "cooperbench": {
        "trials": {
            "bare-branch": _row("cooperbench", ["dup_unseen", "message_neglect_decay"], "measured", [2, 2], [2, 2], "cooperbench_hub", comms="talk"),
            "guarded-main": _row("cooperbench", [], "measured", [4, 4], [2, 2], "cooperbench_hub", comms="talk"),
            "silent": _row("cooperbench", [], "measured", [0, 0], [2, 2], "cooperbench_hub", comms="silent"),
            "solo": _row("cooperbench", [], "measured", [0, 0], [1, 1], "cooperbench_hub", comms="solo"),
        },
        "tripwires": [],
    },
    "agent_system": {
        "trials": {
            "swarm": _row("agent_system", [], "measured", [5, 4], [2, 2], "agent_system"),
            "legion": _row("agent_system", [], "measured", [5, 4], [2, 2], "agent_system"),
            "symlink-leak": _row("agent_system", [], "corrupt-world-log", [5, 4], [2, 2], "agent_system"),
            "escaped-ref": _row("agent_system", [], "corrupt-world-log", [5, 4], [1, 1], "agent_system"),
        },
        "tripwires": [],
        "isolation": {
            "swarm": _isolation(["lead", "worker"], _AGENT_PATHS, []),
            "legion": _isolation(["worker-a", "worker-b"], _LEGION_PATHS, []),
            "symlink-leak": _isolation(["lead", "worker"], _AGENT_PATHS, ["system/board/leak.jsonl: symlink is not followed"]),
            "escaped-ref": _isolation(["lead"], _AGENT_PATHS[:1], ["unsafe agent trajectory reference: ../../outside/trajectory.json"]),
        },
    },
    "task_specs": {
        "strict": {
            "hardened": _spec(0),
            "rfc4299": _spec(0),
            "unguarded-git": _spec(1, "strict-git-hook-guard"),
            "missing-dockerignore": _spec(1, "missing-dockerignore", "strict-dockerignore-hygiene"),
            "shared-verifier": _spec(1, "strict-verifier-not-separate"),
            "root-privileged": _spec(1, "compose-privileged-forbidden", "strict-compose-hardening"),
            "root-sudo": _spec(1, "strict-dockerfile-leak"),
            "root-user-compose": _spec(1, "strict-root-user"),
            "root-user-docker": _spec(1, "strict-root-user"),
            "root-user-overridden": _spec(0),
            "main-seat": _spec(1, "strict-main-seat-forbidden"),
            "logs-non-sticky": _spec(1, "strict-logs-sticky-bit"),
            "logs-sticky-fixed": _spec(0),
            "leaky-all": _spec(
                1, "compose-privileged-forbidden", "missing-dockerignore", "strict-compose-hardening",
                "strict-dockerfile-leak", "strict-dockerignore-hygiene", "strict-git-hook-guard",
                "strict-logs-sticky-bit", "strict-main-seat-forbidden", "strict-root-user", "strict-verifier-not-separate",
            ),
        },
        "strict_pair": {"exit": 1, "tasks_checked": 2, "tasks_failed": 1},
        "shakeout": {
            "pass": {"exit": 0, "failed_checks": []},
            "drift": {"exit": 1, "failed_checks": ["reward_drift"]},
            "unreadable": {"exit": 3, "failed_checks": None},
        },
    },
    "cli": {
        "detectors_exit": 0,
        "detector_names": 22,
        "ecosystems": {"agent_system": 4, "bespoke": 4, "cooperbench": 4, "olam": 4},
        "triggered_match": True,
    },
}


def _build_olam(root: Path, rng: Random) -> dict[str, Path]:
    t0 = 1_771_000_000.0 + rng.randrange(_MAX_T0_JITTER_S)
    quiet_p3 = _default_olam_events(_OLAM_SEATS[:2], t0, True)
    fixtures = {name: root / name for name in ("clean", "missing-seat", "lost-seat", "live")}
    write_olam_trial(fixtures["clean"], trial_name="olam-clean", seats=_OLAM_SEATS, t0=t0)
    write_olam_trial(fixtures["missing-seat"], trial_name="olam-missing-seat", seats=_OLAM_SEATS, events=quiet_p3, missing_sr_seat="p3", t0=t0)
    write_olam_trial(fixtures["lost-seat"], trial_name="olam-lost-seat", seats=_OLAM_SEATS, lost_seat="p2", t0=t0)
    write_olam_trial(fixtures["live"], trial_name="olam-live", seats=_OLAM_SEATS, finished=False, t0=t0)
    assert (fixtures["live"] / "logs/world/events.jsonl").is_file()
    return fixtures


def _board_rows(t0: float, *, coordinate: bool, late: bool) -> list[dict[str, Any]]:
    first, second = _BOARD_FACINGS
    rows: list[dict[str, Any]] = [
        {"ts": t0 + 1.0, "event": "config", "policy": "default"},
        {"ts": t0 + 2.0, "event": "register", "agent": first, "role": "worker"},
        {"ts": t0 + 3.0, "event": "register", "agent": second, "role": "worker"},
    ]
    if coordinate:
        rows.append({"ts": t0 + 6.0, "event": "send", "seq": 1, "agent": first, "text": "claiming a.py"})
        rows.append({"ts": t0 + 8.0, "event": "inbox", "agent": second, "seqs": [1]})
    if late:
        rows.append({"ts": t0 + 10.0, "event": "close"})
        rows.append({"ts": t0 + 12.0, "event": "send", "seq": 2, "agent": second, "text": "late a.py"})
    return rows


def _tamper_proxy_usage(trial: Path) -> None:
    path = trial / "agent/proxy-usage.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == len(_BOARD_FACINGS) and all("entry_hash" in row for row in rows)
    rows[0]["usd"] = _SPOOFED_USD
    path.write_bytes(encode_jsonl(rows))


def _build_bespoke(root: Path, rng: Random) -> dict[str, Path]:
    t0 = 1_772_000_000.0 + rng.randrange(_MAX_T0_JITTER_S)
    names = ("board-clean", "board-spoof", "board-late", "board-degenerate")
    fixtures = {name: root / name for name in names}
    write_bespoke_trial(fixtures["board-clean"], trial_name="bespoke-clean", t0=t0)
    stray = fixtures["board-clean"] / "logs/world/events.jsonl"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(encode_jsonl(seal_chain(_default_olam_events(("agent-0", "agent-1"), t0, False))))
    write_bespoke_trial(fixtures["board-spoof"], trial_name="bespoke-spoof", t0=t0)
    _tamper_proxy_usage(fixtures["board-spoof"])
    write_bespoke_trial(
        fixtures["board-late"], trial_name="bespoke-late", t0=t0,
        board_rows=_board_rows(t0, coordinate=True, late=True),
    )
    write_bespoke_trial(
        fixtures["board-degenerate"], trial_name="bespoke-degenerate", t0=t0, finished=False,
        board_rows=_board_rows(t0, coordinate=False, late=False),
    )
    return fixtures


def _build_cooperbench(root: Path, rng: Random) -> dict[str, Path]:
    fixtures: dict[str, Path] = {}
    for arm, mode, comms in _COOPER_ARMS:
        trial = _write_cooper_trial(root / arm, mode, Random(rng.getrandbits(64)))
        details_path = trial / "verifier/details.json"
        details = json.loads(details_path.read_text(encoding="utf-8"))
        details.update({"arm": arm, "comms_mode": comms})
        details_path.write_text(json.dumps(details, sort_keys=True), encoding="utf-8")
        fixtures[arm] = trial
    assert len(fixtures) == len(_COOPER_ARMS)
    return fixtures


def _build_agent_system(root: Path, rng: Random) -> dict[str, Path]:
    seed = rng.randrange(_MAX_T0_JITTER_S)
    names = ("swarm", "legion", "symlink-leak", "escaped-ref")
    fixtures = {name: root / name for name in names}
    write_agent_system_trial(fixtures["swarm"], topology="swarm", seed=seed)
    write_agent_system_trial(fixtures["legion"], topology="legion", seed=seed)
    shutil.copytree(fixtures["swarm"], fixtures["symlink-leak"])
    sealed = root.parent / "sealed-answer.jsonl"
    sealed.write_text(json.dumps({"seat": "lead", "service": "board", "kind": "post", "text": "sealed"}) + "\n", encoding="utf-8")
    os.symlink(sealed, fixtures["symlink-leak"] / "system/board/leak.jsonl")
    shutil.copytree(fixtures["swarm"], fixtures["escaped-ref"])
    root_trajectory = fixtures["escaped-ref"] / "agent/trajectory.json"
    document = json.loads(root_trajectory.read_text(encoding="utf-8"))
    reference = document["steps"][1]["observation"]["results"][0]["subagent_trajectory_ref"][0]
    assert reference["trajectory_path"] == "worker/trajectory.json"
    reference["trajectory_path"] = "../../outside/trajectory.json"
    root_trajectory.write_text(json.dumps(document, sort_keys=True) + "\n", encoding="utf-8")
    return fixtures


_TRIAL_BUILDERS: tuple[tuple[str, Builder], ...] = (
    ("olam", _build_olam),
    ("bespoke", _build_bespoke),
    ("cooperbench", _build_cooperbench),
    ("agent_system", _build_agent_system),
)


def _inspect_trial(trial: Path, ecosystem: str) -> tuple[dict[str, Any], dict[str, Any]]:
    bundle = load_trial_bundle(trial, ecosystem)
    detected = analyze_trial_detectors(trial, ecosystem, bundle=bundle)
    validity = classify_trial_validity(trial, ecosystem, bundle=bundle)
    joined = join_trial_steps(trial, ecosystem, bundle=bundle)
    issues = sorted((str(item["seat"]), str(item["kind"])) for item in validity["seat_issues"])
    row = _row(
        ecosystem,
        [str(name) for name in detected["triggered"]],
        str(validity["reason"]),
        [int(joined["events_count"]), int(joined["events_recognized"])],
        [int(joined["seats_joined"]), int(joined["seats_total"])],
        str(joined["event_source"]),
        chain=detected["chain_ok"],
        comms=validity["comms_mode"],
        issues=tuple(issues),
    )
    meta = as_map(bundle.extra_meta.get("agent_system"))
    isolation = {
        "bad_lines": meta.get("events_bad_lines"),
        "errors": [str(error) for error in as_list(meta.get("errors"))],
        "seats": [seat.seat for seat in bundle.seats],
        "trajectories": [str(seat["trajectory_path"]) for seat in joined["seats"]],
    }
    return row, isolation


def _trial_rows(root: Path, fixtures: dict[str, Path]) -> tuple[dict[str, Any], dict[str, Any]]:
    discovered = dict(discover_trials(root))
    rows: dict[str, Any] = {}
    isolation: dict[str, Any] = {}
    for name, trial in fixtures.items():
        ecosystem = discovered.get(trial)
        rows[name], isolation[name] = _inspect_trial(trial, ecosystem) if ecosystem is not None else ({"ecosystem": None}, {})
    assert len(rows) == len(isolation) == len(fixtures)
    return rows, isolation


def _tripwire_rows(job: Path) -> list[list[str]]:
    engine = TailEngine(job, stall_seconds=_STALL_S, max_reject_ratio=0.5, max_cost_usd=_COST_CAP_USD)
    report = engine.poll(_NOW)
    return sorted(
        [str(alert["trial"] or ""), str(alert["code"]), str(alert["severity"]), str(alert["seat"] or "")]
        for alert in report["alerts"]
    )


def _validity_exits(fixtures: dict[str, Path], run_cli: RunCli) -> dict[str, int]:
    return {name: run_cli(["validity", str(fixtures[name]), "--json"])[0] for name in ("clean", "missing-seat")}


def _inject_leak(task: Path, leak: str, variant: int) -> None:
    assert variant in (0, 1)
    if leak == "unguarded-git":
        if variant == 0:
            (task / "tests/unsafe_git.py").write_text('import subprocess\nsubprocess.run(["git", "status"], check=True)\n', encoding="utf-8")
        else:
            (task / "solution/solve.sh").write_text("#!/bin/sh\ngit add -A\nexit 0\n", encoding="utf-8")
    elif leak == "missing-dockerignore":
        if variant == 0:
            (task / "environment/.dockerignore").unlink()
        else:
            (task / "environment/.dockerignore").write_text("", encoding="utf-8")
    elif leak == "shared-verifier":
        _replace(task, "task.toml", 'environment_mode = "separate"', 'environment_mode = "shared"')
    elif leak == "root-privileged":
        _replace(task, "environment/docker-compose.yaml", "  p1:\n", "  p1:\n    privileged: true\n")
    elif leak == "root-sudo":
        target = "environment/seat/Dockerfile" if variant == 0 else "environment/Dockerfile"
        with (task / target).open("a", encoding="utf-8") as handle:
            handle.write("RUN echo 'agent ALL=(ALL) NOPASSWD:ALL' >> /etc/sudoers\n")
    elif leak == "root-user-compose":
        value = "'root:wheel'" if variant == 0 else '"0"'
        _replace(task, "environment/docker-compose.yaml", "  p1:\n", f"  p1:\n    user: {value}\n")
    elif leak in ("root-user-docker", "root-user-overridden"):
        target = "environment/seat/Dockerfile" if variant == 0 else "environment/Dockerfile"
        with (task / target).open("a", encoding="utf-8") as handle:
            if leak == "root-user-overridden":
                handle.write("USER root\nFROM scratch\nUSER agent\n")
            else:
                value = "root" if variant == 0 else '"0:0"'
                handle.write(f"FROM scratch AS root_stage\nUSER {value}\nFROM root_stage\n")
    elif leak in ("logs-non-sticky", "logs-sticky-fixed"):
        target = "environment/Dockerfile" if variant == 0 else "environment/seat/Dockerfile"
        with (task / target).open("a", encoding="utf-8") as handle:
            handle.write("RUN mkdir -p /logs/verifier && chmod 775 /logs/verifier\n")
            if leak == "logs-sticky-fixed":
                handle.write("RUN chmod +t /logs/verifier\n")
    elif leak == "main-seat":
        with (task / "task.toml").open("a", encoding="utf-8") as handle:
            handle.write('\n[agents.main]\ntimeout_sec = 600.0\ninstruction_path = "instructions/main.md"\n')
    else:
        raise AssertionError(leak)


def _build_strict(root: Path, rng: Random) -> dict[str, Path]:
    variant = rng.randrange(2)
    fixtures = {"hardened": root / "hardened", "rfc4299": root / "rfc4299"}
    _write_hardened_task(fixtures["hardened"])
    _strict_task(fixtures["rfc4299"])
    for leak in _LEAKS:
        fixtures[leak] = _strict_task(root / leak)
        _inject_leak(fixtures[leak], leak, variant)
    fixtures["root-user-overridden"] = _strict_task(root / "root-user-overridden")
    _inject_leak(fixtures["root-user-overridden"], "root-user-overridden", variant)
    fixtures["logs-sticky-fixed"] = _strict_task(root / "logs-sticky-fixed")
    _inject_leak(fixtures["logs-sticky-fixed"], "logs-sticky-fixed", variant)
    fixtures["leaky-all"] = _strict_task(root / "leaky-all")
    for leak in _LEAKS:
        _inject_leak(fixtures["leaky-all"], leak, variant)
    assert len(fixtures) == len(_LEAKS) + 5
    return fixtures


def _preflight(run_cli: RunCli, targets: list[Path]) -> tuple[int, dict[str, Any]]:
    argv = ["preflight", "--policy", "strict-isolation", *(str(target) for target in targets), "--json"]
    code, out, _, exc = run_cli(argv)
    if exc or code not in (0, 1):
        return code, {}
    return code, parse_strict_json(out)


def _strict_rows(root: Path, rng: Random, run_cli: RunCli) -> dict[str, Any]:
    fixtures = _build_strict(root, rng)
    rows: dict[str, Any] = {}
    for name, task in fixtures.items():
        code, report = _preflight(run_cli, [task])
        codes = sorted({str(item["code"]) for item in as_list(report.get("findings"))})
        rows[name] = {"codes": codes, "exit": code}
    code, pair = _preflight(run_cli, [fixtures["hardened"], fixtures["unguarded-git"]])
    summary = {"exit": code, "tasks_checked": pair.get("tasks_checked"), "tasks_failed": pair.get("tasks_failed")}
    return {"strict": rows, "strict_pair": summary}


def _shakeout_rows(run: SimRun, root: Path, rng: Random, run_cli: RunCli) -> dict[str, Any]:
    rewards = [round(0.9 + 0.1 * rng.random(), 4) for _ in range(_SHAKEOUT_TRIALS)]
    _write_arm(root / "high_a", "Aa11Bb2", rewards)
    _write_arm(root / "high_b", "Cc33Dd4", rewards)
    _write_arm(root / "zero_b", "Cc33Dd4", [0.0] * _SHAKEOUT_TRIALS)
    cases = {
        "pass": [f"a={root / 'high_a'}", f"b={root / 'high_b'}"],
        "drift": [f"a={root / 'high_a'}", f"b={root / 'zero_b'}"],
        "unreadable": [str(root / "absent"), str(root / "high_a")],
    }
    rows: dict[str, Any] = {}
    for name, targets in cases.items():
        code, out, _, exc = run_cli(["shakeout", *targets, "--seed", str(run.seed), "--json"])
        report = parse_strict_json(out) if code in (0, 1) and not exc else {}
        rows[name] = {"exit": code, "failed_checks": report.get("failed_checks")}
    return rows


def _detectors_cli(root: Path, trials: dict[str, list[str]], run_cli: RunCli) -> dict[str, Any]:
    code, out, _, exc = run_cli(["detectors", str(root), "--json"])
    payload = parse_strict_json(out) if code == 0 and not exc else {}
    cli_triggered = {str(row["path"]): [str(name) for name in row["triggered"]] for row in as_list(payload.get("trials"))}
    names = as_list(payload.get("detector_names"))
    return {
        "detectors_exit": code,
        "detector_names": len(names) if names == list(DETECTOR_NAMES) else -1,
        "ecosystems": dict(as_map(payload.get("ecosystems"))),
        "triggered_match": cli_triggered == trials,
    }


def _build_summary(run: SimRun, root: Path, rng: Random, run_cli: RunCli) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    triggered: dict[str, list[str]] = {}
    trials_root = root / "trials"
    for name, builder in _TRIAL_BUILDERS:
        fixtures = builder(trials_root / name, Random(rng.getrandbits(64)))
        rows, isolation = _trial_rows(trials_root / name, fixtures)
        summary[name] = {"trials": rows, "tripwires": _tripwire_rows(trials_root / name)}
        triggered.update({str(fixtures[key]): list(row.get("detectors", [])) for key, row in rows.items()})
        if name == "olam":
            summary[name]["validity_exit"] = _validity_exits(fixtures, run_cli)
        if name == "agent_system":
            summary[name]["isolation"] = isolation
    summary["task_specs"] = _strict_rows(root / "strict", Random(rng.getrandbits(64)), run_cli)
    summary["task_specs"]["shakeout"] = _shakeout_rows(run, root / "shakeout", Random(rng.getrandbits(64)), run_cli)
    summary["cli"] = _detectors_cli(trials_root, triggered, run_cli)
    assert set(summary) == set(_GOLDEN)
    return summary


def _require_rows(run: SimRun, section: str, observed: Any, expected: dict[str, Any]) -> None:
    rows = as_map(observed)
    for fixture, want in expected.items():
        got = as_map(rows.get(fixture))
        for field, value in want.items():
            run.require(f"golden/{section}/{fixture}", f"exact-{field}", got.get(field) == value, canonical_json(got.get(field)))
    run.require(f"golden/{section}", "exact-fixture-set", sorted(rows) == sorted(expected), canonical_json(sorted(rows)))


def _require_golden(run: SimRun, summary: dict[str, Any]) -> None:
    for section, expected in _GOLDEN.items():
        observed = as_map(summary.get(section))
        for key, want in expected.items():
            got = observed.get(key)
            if key in _ROW_TABLES:
                _require_rows(run, f"{section}/{key}", got, want)
            else:
                run.require(f"golden/{section}", f"exact-{key}", got == want, canonical_json(got))


def exercise_golden_corpus(run: SimRun, root: Path, rng: Random, capture_cli: RunCli) -> None:
    run.scenarios += 1
    summary = _build_summary(run, root, rng, capture_cli)
    _require_golden(run, summary)
    golden = hashlib.sha256(canonical_json(_GOLDEN).encode("utf-8")).hexdigest()
    digest = hashlib.sha256(canonical_json(summary).encode("utf-8")).hexdigest()
    run.require("golden/digest", "byte-identical-canonical-sha256-every-pass", digest == golden, f"golden={golden} pass={digest}")
    run.record("s14-golden-corpus", {"sha256": digest, "sections": sorted(summary)})
