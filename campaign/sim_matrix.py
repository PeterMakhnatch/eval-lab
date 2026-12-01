from __future__ import annotations

import contextlib
import copy
import io
import json
import re
from dataclasses import replace
from pathlib import Path
from random import Random
from typing import Any

from campaign import cli, matrix, plan
from campaign.sim_spend import Checks
from worldwatch import _compare_triad, _preflight_strict

MUTATIONS = {
    "matrix-unequal-turns": "matrix-turn-conservation",
    "matrix-unsealed-silent": "matrix-silent-channel-sealed",
    "matrix-inline-secret": "matrix-no-inline-secrets",
}
_ARTIFACTS = ("plan.toml", "matrix.json", "rosters/solo.json", "rosters/team.json")
_SECRET_RE = re.compile(
    r"sk-or-v1-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|AKIA[A-Z0-9]{12,}|Bearer "
)


def _configs(seed: int, root: Path) -> tuple[matrix.MatrixConfig, ...]:
    rng = Random(seed ^ 0xD6A8)
    configs = []
    for index in range(4):
        base = root / f"config-{index}"
        seats = rng.randint(2, 7)
        provider = ("openrouter", "local", "openrouter", "local")[index]
        budget = None if index % 2 == 0 else seats * (0.2 + 0.05 * rng.randrange(4))
        key_env = "OPENROUTER_KEY_MATRIX" if provider == "openrouter" and index == 0 else None
        configs.append(matrix.MatrixConfig(
            family=f"matrix-sim-{index}",
            task_dir=base / "tasks",
            model=f"{provider}/sim/model",
            provider=provider,
            k_seats=seats,
            max_turns_per_seat=rng.randint(8, 60),
            budget_usd=budget,
            guard=index % 2 == 0,
            naming=("muster", "silent")[index % 2],
            seed=rng.getrandbits(64),
            attempts=1 + index % 2,
            concurrency=1 + index % 3,
            env=("docker", "daytona")[index % 2],
            key_env=key_env,
            harbor=base / "bin" / "harbor",
            cwd=base,
            output_root=base / "output",
            state_root=base / "state",
            ledger=base / "ledger.jsonl",
            roster=None,
        ))
    return tuple(configs)


def _artifacts(root: Path) -> dict[str, bytes]:
    return {name: (root / name).read_bytes() for name in _ARTIFACTS}


def _deterministic(
    run: Checks, config: matrix.MatrixConfig, root: Path
) -> tuple[matrix.MatrixSpec, dict[str, Any], dict[str, bytes]]:
    run.step = "matrix/deterministic-output"
    spec = matrix.build_matrix(config)
    target = root / "plan"
    first_doc = matrix.write_matrix_plan(config, target)
    artifacts = _artifacts(target)
    second_doc = matrix.write_matrix_plan(config, target)
    same = artifacts == _artifacts(target)
    valid = matrix.verify_matrix_lock_digest(first_doc) and matrix.verify_matrix_lock_digest(second_doc)
    loaded = json.loads(artifacts["matrix.json"])
    valid &= matrix.verify_matrix_lock_digest(loaded)
    run.check(same and valid, "matrix-deterministic-output", config.family)
    return spec, loaded, artifacts


def _check_conservation(
    run: Checks, config: matrix.MatrixConfig, spec: matrix.MatrixSpec,
    doc: dict[str, Any], mutation: str | None,
) -> None:
    checked = copy.deepcopy(doc) if mutation == "matrix-unequal-turns" else doc
    if mutation == "matrix-unequal-turns":
        checked["arms"][0]["total_max_turns"] += 1
    arms = checked["arms"]
    turns = spec.total_turns_budget == config.k_seats * config.max_turns_per_seat
    turns &= all(arm["total_max_turns"] == spec.total_turns_budget for arm in arms)
    turns &= len(arms) == len(spec.arms)
    usd = all(
        arm["budget_micro"] == spec.arm_budget_micro
        and arm["per_seat_budget_micro"] * arm["k_seats"] == arm["budget_micro"]
        and arm["per_seat_budget_micro"] == (
            spec.arm_budget_micro if arm["role"] == "S1" else spec.per_seat_budget_micro
        )
        for arm in arms
    )
    if config.budget_usd is not None:
        usd &= spec.arm_budget_micro == round(config.budget_usd * 1_000_000)
    else:
        turn_micro = spec.total_turns_budget * round(matrix.DEFAULT_USD_PER_TURN * 1_000_000)
        seat_micro = config.k_seats * round(matrix.DEFAULT_MIN_SEAT_USD * 1_000_000)
        usd &= spec.arm_budget_micro == max(turn_micro, seat_micro)
    run.step = "matrix/conservation"
    run.check(turns, "matrix-turn-conservation", repr(arms))
    run.check(usd, "matrix-usd-conservation", repr(arms))


def _silent_values(provider: str) -> dict[str, Any]:
    return {
        "channel": False,
        "channel_sealed": True,
        "silent": True,
        "comms_mode": "silent",
        "requires_channel": False,
        "direct_messages": False,
        "inbox_enabled": False,
        "notices_enabled": False,
        "allow_push": False,
        "push_enabled": False,
        "git_push": False,
        "agent_network_mode": "no-network",
        "allow_internet": False,
        "allow_unenforced_network": False,
        "verifier_environment_mode": "separate",
        "budget_enforced": True,
        "model_upstream": "local" if provider == "local" else "api",
    }


def _check_isolation(
    run: Checks, config: matrix.MatrixConfig, doc: dict[str, Any], mutation: str | None
) -> None:
    checked = copy.deepcopy(doc) if mutation == "matrix-unsealed-silent" else doc
    if mutation == "matrix-unsealed-silent":
        silent = next(arm for arm in checked["arms"] if arm["role"] == "S0k")
        silent["isolation"]["channel_sealed"] = False
    silent = [arm for arm in checked["arms"] if arm["role"] == "S0k"]
    required = _silent_values(config.provider)
    sealed = len(silent) == 1 and all(
        arm["isolation"].get(key) == value for arm in silent for key, value in required.items()
    )
    findings: list[dict[str, Any]] = []
    _preflight_strict._check_config(doc, config.family, findings)
    run.step = "matrix/isolation"
    run.check(sealed, "matrix-silent-channel-sealed", repr(silent))
    run.check(findings == [], "matrix-strict-isolation", repr(findings))


def _check_roundtrip(
    run: Checks, spec: matrix.MatrixSpec, doc: dict[str, Any], root: Path,
    artifacts: dict[str, bytes],
) -> plan.Plan:
    run.step = "matrix/plan-roundtrip"
    path = root / "plan" / "plan.toml"
    loaded = plan.load(path)
    parsed = plan.parse(path.read_bytes(), path)
    rendered = matrix.render_plan_toml(spec, root / "plan")
    rosters = all(
        json.loads(artifacts[f"rosters/{kind}.json"]) == matrix.build_roster_payload(spec, kind)
        for kind in ("solo", "team")
    )
    ok = loaded == parsed and rendered.encode() == artifacts["plan.toml"] and rosters
    ok &= json.loads(artifacts["matrix.json"]) == doc
    run.check(ok, "matrix-plan-roundtrip", str(path))
    return loaded


def _check_exec(run: Checks, spec: matrix.MatrixSpec, loaded: plan.Plan) -> None:
    resolved = True
    for arm in spec.arms:
        argv = matrix.resolve_exec_arm_argv(loaded, arm.name)
        expected, _ = plan.arm_command(
            loaded, arm.name, arm.tasks, spec.config.attempts, spec.config.concurrency
        )
        resolved &= argv == expected and all("{" not in arg and "}" not in arg for arg in argv)
    run.step = "matrix/exec-arm-resolution"
    run.check(resolved, "matrix-exec-arm-resolution", loaded.id)


def _check_secrets(run: Checks, artifacts: dict[str, bytes], mutation: str | None) -> None:
    texts = [payload.decode() for payload in artifacts.values()]
    if mutation == "matrix-inline-secret":
        texts.append("sk-" + "a" * 24)
    clean = all(_SECRET_RE.search(text) is None for text in texts)
    run.step = "matrix/no-inline-secrets"
    run.check(clean, "matrix-no-inline-secrets", f"{len(texts)} artifact texts")


def _check_triad(run: Checks, doc: dict[str, Any]) -> None:
    rewards = {"S1": 0.25, "S0k": 0.4, "Sk": 0.65, "Sk_guard": 0.75}
    entries: list[dict[str, Any]] = []
    for arm in doc["arms"]:
        reward = rewards[arm["role"]]
        entries.append({
            "arm": arm["name"],
            "role": arm["role"],
            "measured": 1,
            "mean_measured_reward": reward,
            "binary_pass_rate": reward,
            "mean_measured_cost_usd": arm["budget_micro"] / 1_000_000,
            "mean_measured_tokens": arm["total_max_turns"] * 100,
        })
    result = _compare_triad.compute_triad_decomposition(entries, require_triad=True)
    expected: dict[str, str | None] = {role: None for role in rewards}
    for entry in entries:
        expected[entry["role"]] = entry["arm"]
    run.step = "matrix/worldwatch-triad"
    run.check(result is not None and result["roles"] == expected, "matrix-worldwatch-triad", repr(result))


def _check_negative(run: Checks, config: matrix.MatrixConfig, doc: dict[str, Any]) -> None:
    cases = (
        replace(config, k_seats=1),
        replace(config, k_seats=65),
        replace(config, max_turns_per_seat=0),
        replace(config, max_turns_per_seat=501),
        replace(config, k_seats=64, max_turns_per_seat=500),
        replace(config, seed=-1),
        replace(config, seed=2**64),
        replace(config, budget_usd=0.0),
        replace(config, budget_usd=float("nan")),
        replace(config, budget_usd=float("inf")),
        replace(config, k_seats=3, budget_usd=0.1),
    )
    rejected = 0
    for candidate in cases:
        try:
            matrix.build_matrix(candidate)
        except matrix.MatrixError:
            rejected += 1
    tampered = copy.deepcopy(doc)
    tampered["total_turns_budget"] += 1
    ok = rejected == len(cases) and not matrix.verify_matrix_lock_digest(tampered)
    run.step = "matrix/negative-boundaries"
    run.check(ok, "matrix-negative-boundaries", f"rejected {rejected} of {len(cases)}")


def _cli_args(config: matrix.MatrixConfig, root: Path) -> list[str]:
    args = [
        "matrix", "--family", config.family, "--task-dir", str(config.task_dir),
        "--model", config.model, "--provider", "openrouter", "--seats", str(config.k_seats),
        "--max-turns", str(config.max_turns_per_seat), "--guard" if config.guard else "--no-guard",
        "--naming", config.naming, "--seed", str(config.seed), "--out", str(root / "cli"),
        "--attempts", str(config.attempts), "--concurrency", str(config.concurrency), "--env", config.env,
        "--harbor", str(config.harbor), "--cwd", str(config.cwd),
        "--output-root", str(config.output_root), "--state-root", str(config.state_root),
        "--ledger", str(config.ledger), "--dry-run", "--json",
    ]
    if config.key_env is not None:
        args.extend(("--key-env", config.key_env))
    return args


def _check_cli(run: Checks, config: matrix.MatrixConfig, root: Path) -> None:
    args = _cli_args(config, root)
    invalid = list(args)
    invalid[invalid.index("--seats") + 1] = "1"
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        good = cli.main(args)
        bad = cli.main(invalid)
    run.step = "matrix/cli"
    run.check(good == 0 and bad == 3, "matrix-cli-exit-codes",
              f"valid {good}, invalid {bad}: {stdout.getvalue()} {stderr.getvalue()}")


def replay(run: Checks, seed: int, root: Path, mutation: str | None = None) -> None:
    assert mutation is None or mutation in MUTATIONS
    root.mkdir(parents=True, exist_ok=True)
    configs = _configs(seed, root)
    first_doc: dict[str, Any] | None = None
    for index, config in enumerate(configs):
        case_root = root / f"case-{index}"
        spec, doc, artifacts = _deterministic(run, config, case_root)
        first_doc = first_doc or doc
        _check_conservation(run, config, spec, doc, mutation)
        _check_isolation(run, config, doc, mutation)
        loaded = _check_roundtrip(run, spec, doc, case_root, artifacts)
        _check_exec(run, spec, loaded)
        _check_secrets(run, artifacts, mutation)
        _check_triad(run, doc)
    assert first_doc is not None
    _check_negative(run, configs[0], first_doc)
    _check_cli(run, configs[0], root / "cli")
