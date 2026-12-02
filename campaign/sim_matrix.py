from __future__ import annotations

import contextlib
import hashlib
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
            task_dir=base / ('tasks "two words" [1]' if index == 2 else "tasks"),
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
    valid &= loaded == first_doc == second_doc and matrix.verify_matrix_lock_digest(loaded)
    run.check(same and valid, "matrix-deterministic-output", config.family)
    tampered = {**loaded, "total_turns_budget": spec.total_turns_budget + 1}
    run.check(not matrix.verify_matrix_lock_digest(tampered), "matrix-detects-changed-lock", config.family)
    return spec, loaded, artifacts


def _check_arm_declarations(
    run: Checks, spec: matrix.MatrixSpec, target: Path, baseline: dict[str, bytes],
) -> None:
    run.step = "matrix/permutation/arm-declarations"
    rotated = replace(spec, arms=(*spec.arms[1:], spec.arms[0]))
    files = {
        f"rosters/{kind}.json": matrix._json_text(matrix.build_roster_payload(rotated, kind)).encode()
        for kind in ("solo", "team")
    }
    files["plan.toml"] = matrix.render_plan_toml(rotated, target).encode()
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    files["matrix.json"] = matrix._json_text(matrix.matrix_to_dict(rotated, artifacts=hashes)).encode()
    changed = [name for name in _ARTIFACTS if files[name] != baseline[name]]
    run.check(not changed, "matrix-arm-declaration-order", f"same lane order; changed {', '.join(changed)}")


def _check_fields(run: Checks, invariant: str, label: str, actual: dict[str, Any], expected: dict[str, Any]) -> None:
    wrong = [key for key, value in expected.items()
             if type(actual.get(key)) is not type(value) or actual[key] != value]
    run.check(not wrong, invariant, f"{label}: {', '.join(wrong)}")


def _check_conservation(
    run: Checks, spec: matrix.MatrixSpec, doc: dict[str, Any], loaded: plan.Plan,
    artifacts: dict[str, bytes], mutation: str | None,
) -> None:
    run.step = "matrix/conservation"
    config = spec.config
    k, t = config.k_seats, config.max_turns_per_seat
    total, micro = k * t, 1_000_000
    budget = (round(config.budget_usd * micro) if config.budget_usd is not None else
              max(total * round(matrix.DEFAULT_USD_PER_TURN * micro), k * round(matrix.DEFAULT_MIN_SEAT_USD * micro)))
    turns, usd = "matrix-turn-conservation", "matrix-usd-conservation"
    _check_fields(run, turns, "spec", vars(spec), {"total_turns_budget": total})
    _check_fields(run, turns, "matrix", doc, {"k_seats": k, "max_turns_per_seat": t, "total_turns_budget": total})
    for name, fields in (("spec", vars(spec)), ("matrix", doc)):
        _check_fields(run, usd, name, fields, {"arm_budget_micro": budget, "per_seat_budget_micro": budget // k})
    roles = ("S1", "S0k", "Sk", "Sk_guard") if config.guard else ("S1", "S0k", "Sk")
    arms, planned = doc["arms"], {arm.name: arm for arm in loaded.arms}
    names = [arm["name"] for arm in arms]
    run.check(sorted(arm["role"] for arm in arms) == sorted(roles) and len(names) == len(set(names))
              and set(names) == set(planned), "matrix-control-roles", config.family)
    _check_fields(run, usd, "money", vars(loaded), {"expected_seats": k, "cap_usd": len(roles) * budget / micro})
    for arm in arms:
        role = arm["role"]
        seats, kind = (1, "solo") if role == "S1" else (k, "team")
        if mutation == "matrix-unequal-turns" and role == "S1":
            arm = {**arm, "total_max_turns": arm["total_max_turns"] + 1}
        _check_fields(run, turns, role, arm, {"k_seats": seats, "max_turns_per_seat": total // seats,
                      "total_max_turns": total, "roster_kind": kind, "roster": f"rosters/{kind}.json"})
        _check_fields(run, usd, role, arm, {"budget_micro": budget, "per_seat_budget_micro": budget // seats})
        if item := planned.get(arm["name"]):
            run.check(item.attempts == config.attempts and str(item.tasks) == arm["tasks"],
                      "matrix-control-plan", role)
            _check_fields(run, usd, role, vars(item),
                          dict.fromkeys(("reserve_usd", "expected_usd", "rerun_reserve_usd"), budget / micro))
    for kind, limit in (("solo", total), ("team", t)):
        each = json.loads(artifacts[f"rosters/{kind}.json"])["each"]
        _check_fields(run, "matrix-control-model", kind, each, {"model_name": config.model})
        _check_fields(run, turns, kind, each.get("kwargs", {}), {"max_turns": limit})


def _isolation_values(role: str, provider: str) -> dict[str, Any]:
    talk = role in ("Sk", "Sk_guard")
    mode = {"S1": "solo", "S0k": "silent", "Sk": "team", "Sk_guard": "team-guard"}[role]
    return {
        "channel": talk, "channel_sealed": not talk, "silent": role == "S0k", "comms_mode": mode,
        "requires_channel": talk, "direct_messages": talk, "inbox_enabled": talk, "notices_enabled": talk,
        "allow_push": False,
        "push_enabled": False,
        "git_push": False,
        "agent_network_mode": "no-network",
        "allow_internet": False,
        "allow_unenforced_network": False,
        "verifier_environment_mode": "separate",
        "budget_enforced": True,
        "model_upstream": "local" if provider == "local" else "api",
        **({"guard": True} if role == "Sk_guard" else {}),
    }


def _check_isolation(
    run: Checks, config: matrix.MatrixConfig, doc: dict[str, Any], mutation: str | None
) -> None:
    run.step = "matrix/isolation"
    _check_fields(run, "matrix-strict-isolation", "matrix", doc,
                  {"strict_isolation": True, "guard": config.guard, "model": config.model, "provider": config.provider})
    for arm in doc["arms"]:
        role, isolation = arm["role"], arm["isolation"]
        if mutation == "matrix-unsealed-silent" and role == "S0k":
            isolation = {**isolation, "channel_sealed": False}
        invariant = "matrix-silent-channel-sealed" if role == "S0k" else "matrix-control-channels"
        _check_fields(run, invariant, role, isolation, _isolation_values(role, config.provider))
        run.check(("guard" in isolation) == (role == "Sk_guard"), "matrix-guard-only-on-guard-arm", role)
    findings: list[dict[str, Any]] = []
    _preflight_strict._check_config(doc, config.family, findings)
    run.check(not findings, "matrix-strict-isolation", f"{len(findings)} findings")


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
    run.step = "matrix/exec-arm-resolution"
    for arm in spec.arms:
        argv = matrix.resolve_exec_arm_argv(loaded, arm.name)
        expected, _ = plan.arm_command(
            loaded, arm.name, arm.tasks, spec.config.attempts, spec.config.concurrency
        )
        flags = set(zip(argv, argv[1:], strict=False))
        values = (str(arm.tasks), str(spec.config.attempts), str(spec.config.concurrency),
                  str(loaded.output_root / arm.name))
        intact = set(zip(("--tasks", "--attempts", "--concurrency", "--out"), values, strict=True)) <= flags
        run.check(argv == expected and intact and not any("{" in arg or "}" in arg for arg in argv),
                  "matrix-exec-arm-resolution", arm.role)
        routed = matrix.route_exec_arm_argv(loaded, arm.name, *values)
        roster = loaded.path.parent / "rosters" / ("solo.json" if arm.role == "S1" else "team.json")
        run.check(("--roster", str(roster)) in zip(routed, routed[1:], strict=False) and values[0] in routed,
                  "matrix-exec-arm-roster", arm.role)


def _check_secrets(run: Checks, artifacts: dict[str, bytes], mutation: str | None) -> None:
    if mutation == "matrix-inline-secret":
        team = json.loads(artifacts["rosters/team.json"])
        team["each"]["env"] = {"API_KEY": "sk-" + "a" * 24}
        artifacts = {**artifacts, "rosters/team.json": json.dumps(team).encode()}
    run.step = "matrix/no-inline-secrets"
    for name, payload in artifacts.items():
        run.check(_SECRET_RE.search(payload.decode()) is None, "matrix-no-inline-secrets", name)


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


def _permuted_tasks(config: matrix.MatrixConfig, conditions: tuple[str, ...], stride: int) -> None:
    assert stride in (-1, 1) and 2 <= config.k_seats <= matrix.MAX_SEATS
    for condition in conditions[::stride]:
        count = 1 if condition == conditions[0] else config.k_seats
        seats = range(1, count + 1)[::stride]
        agents = "".join(f"\n[agents.p{seat}]\n" for seat in seats)
        for instance in ("instance-a", "instance-b")[::stride]:
            task = config.task_dir / condition / instance
            task.mkdir(parents=True)
            text = f'schema_version = "1.4"\n[task]\nname = "{instance}"\n[metadata]\nseats_count = {count}\n'
            (task / "task.toml").write_text(text + agents, encoding="utf-8")


def _check_permutations(run: Checks, config: matrix.MatrixConfig, root: Path) -> None:
    run.step = "matrix/permutation/task-arm-seat-inputs"
    root.mkdir()
    source, roster, supply, tasks = (root / name for name in ("source.json", "base.json", "supply", "tasks"))
    roster.symlink_to(source.name)
    tasks.symlink_to(supply.name, target_is_directory=True)
    config = replace(config, task_dir=tasks, roster=roster, guard=True)
    k = config.k_seats
    conditions = (f"solo-x{k}", f"indep-{k}", f"team-{k}", f"team-{k}-fenced")
    kwargs = {"suppress_max_turns_warning": False, "record_terminal_session": True, "max_turns": 1}
    each = {"name": "terminus-2", "kwargs": kwargs, "model_name": "fixture/overridden"}
    template = {"each": each, "about": "permutation fixture"}
    target, first = root / "plan", {}
    for stride in (1, -1):
        supply.mkdir()
        _permuted_tasks(config, conditions, stride)
        raw = json.dumps(template, sort_keys=stride == -1).encode()
        source.write_bytes(raw)
        matrix.write_matrix_plan(config, target)
        files = _artifacts(target)
        doc = json.loads(files["matrix.json"])
        hashes = {n: hashlib.sha256(data).hexdigest() for n, data in files.items() if n != "matrix.json"}
        run.check(doc["artifacts"] == hashes and matrix.verify_matrix_lock_digest(doc),
                  "matrix-permutation-artifact-hashes", f"order {stride}")
        loaded = plan.load(target / "plan.toml")
        by_role = {arm["role"]: arm for arm in doc["arms"]}
        for role, condition in zip(("S1", "S0k", "Sk", "Sk_guard"), conditions, strict=True):
            arm = by_role[role]
            run.check(arm["tasks"] == str(tasks / condition) and loaded.arm(arm["name"]).tasks == tasks / condition,
                      "matrix-permutation-condition", role)
        run.check(sorted(doc["lane_order"]) == sorted(arm.name for arm in loaded.arms)
                  and tuple(doc["lane_order"]) == loaded.lanes[0].arms, "matrix-permutation-lane", f"order {stride}")
        for kind, limit in (("solo", k * config.max_turns_per_seat), ("team", config.max_turns_per_seat)):
            actual = json.loads(files[f"rosters/{kind}.json"])["each"]
            _check_fields(run, "matrix-roster-template", kind, actual, {"name": each["name"], "model_name": config.model})
            _check_fields(run, "matrix-roster-template", kind, actual["kwargs"], kwargs | {"max_turns": limit})
        run.check(roster.readlink() == Path(source.name) and source.read_bytes() == raw,
                  "matrix-roster-input-unchanged", f"order {stride}")
        if stride == 1:
            first = files
            supply.rename(root / "first-supply")
            target.rename(root / "first-plan")
        else:
            for name in _ARTIFACTS:
                run.check(files[name] == first[name], "matrix-input-order-invariance", name)


def _tree(root: Path) -> dict[Path, bytes | Path | None]:
    result: dict[Path, bytes | Path | None] = {}
    dirs = [root]
    for _ in range(32):
        if not dirs:
            return result
        for path in dirs.pop().iterdir():
            assert len(result) < 128
            name = path.relative_to(root)
            if path.is_symlink():
                result[name] = path.readlink()
            elif path.is_dir():
                result[name] = None
                dirs.append(path)
            else:
                result[name] = path.read_bytes()
    raise AssertionError("refusal fixture exceeds directory bound")


def _refuse(
    run: Checks, config: matrix.MatrixConfig, root: Path, label: str, targets: tuple[Path, ...],
) -> None:
    run.step = f"matrix/refusal/{label}"
    before = _tree(root)
    for target in targets:
        location = "existing destination" if target.exists() else "new destination"
        try:
            matrix.write_matrix_plan(config, target)
        except matrix.MatrixError:
            refused = True
        else:
            refused = False
        run.check(refused, "matrix-rejects-config", location)
        run.check(_tree(root) == before, "matrix-refusal-leaves-tree-unchanged", location)


def _check_negative(run: Checks, config: matrix.MatrixConfig, root: Path) -> None:
    existing = root / "existing"
    (existing / "rosters").mkdir(parents=True)
    for name in (*_ARTIFACTS, "unrelated"):
        (existing / name).write_bytes(b"prior contents\n")
    targets = (root / "fresh" / "plan", existing)
    config = replace(config, task_dir=root / "tasks", output_root=root / "out", state_root=root / "state",
                     ledger=root / "ledger", cwd=root, harbor=root / "harbor")
    token = "sk-" + "syntheticDSTfixture0000"
    cases: dict[str, tuple[Any, ...]] = {
        "k_seats": (True, 0, 1, -1, matrix.MAX_SEATS + 1),
        "max_turns_per_seat": (True, 0, -1, matrix.MAX_TURNS_PER_SEAT + 1),
        "seed": (-1, matrix.MAX_SEED), "budget_usd": (True, 0, -1, 10_001, float("nan"), float("inf")),
        "task_dir": (Path("relative"), root / "tasks\n", root / "{tasks}"),
        "output_root": (Path("relative"), root / "out\n", root / "{out}"),
        "model": ("openrouter/sim/" + token,), "family": (token,),
        "key_env": ("OPENROUTER_KEY_" + "AKIA" + "SYNTHETICFIXTURE0000",),
    }
    for field, values in cases.items():
        for i, value in enumerate(values):
            _refuse(run, replace(config, **{field: value}), root, f"{field}-{i}", targets)
    _refuse(run, replace(config, k_seats=64, max_turns_per_seat=500), root, "total-turns", targets)
    _refuse(run, replace(config, k_seats=3, budget_usd=0.1), root, "fractional-micro", targets)
    for label, name in (("braces", "{out}"), ("nonprintable", "dest\n"), ("argv-token", token)):
        _refuse(run, config, root, label, (root / name,))
    zone, alias = root / "zone", root / "zone-alias"
    zone.mkdir()
    alias.symlink_to(zone.name, target_is_directory=True)
    for field, parent in (("state_root", "output_root"), ("output_root", "state_root"),
                          ("ledger", "output_root"), ("ledger", "state_root")):
        _refuse(run, replace(config, **{field: alias / "nested", parent: zone}), root, f"alias-{field}-{parent}", targets)
    source, roster = root / "source.json", root / "roster.json"
    roster.symlink_to(source.name)
    candidate = replace(config, roster=roster)
    for label, raw in (
        ("empty-seats", '{"participants":[]}'), ("duplicate-seats", '{"participants":[{"seat":"a"},{"seat":"a"}]}'),
        ("missing-each", '{}'), ("invalid-seat", '{"each":{"seat":"a"}}'), ("invalid-each", '{"each":[]}'),
        ("invalid-kwargs", '{"each":{"kwargs":[]}}'), ("duplicate-key", '{"each":{},"each":{}}'),
        ("env-token", json.dumps({"each": {"env": {"FIXTURE": token}}})),
        ("argv-token", json.dumps({"each": {"kwargs": {"argv": [token]}}})),
        ("metadata-token", json.dumps({"each": {}, "about": token})),
    ):
        source.write_text(raw, encoding="utf-8")
        _refuse(run, candidate, root, f"roster-{label}", targets)
    (existing / "plan.toml").unlink()
    (existing / "plan.toml").mkdir()
    _refuse(run, config, root, "plan-destination-directory", (existing,))


def _cli_args(config: matrix.MatrixConfig, out: Path) -> list[str]:
    args = [
        "matrix", "--family", config.family, "--task-dir", str(config.task_dir),
        "--model", config.model, "--provider", config.provider, "--seats", str(config.k_seats),
        "--max-turns", str(config.max_turns_per_seat), "--guard" if config.guard else "--no-guard",
        "--naming", config.naming, "--seed", str(config.seed), "--out", str(out),
        "--attempts", str(config.attempts), "--concurrency", str(config.concurrency), "--env", config.env,
        "--harbor", str(config.harbor), "--cwd", str(config.cwd),
        "--output-root", str(config.output_root), "--state-root", str(config.state_root),
        "--ledger", str(config.ledger), "--json",
    ]
    if config.key_env is not None:
        args.extend(("--key-env", config.key_env))
    if config.roster is not None:
        args.extend(("--roster", str(config.roster)))
    if config.budget_usd is not None:
        args.extend(("--budget-usd", str(config.budget_usd)))
    return args


def _cli_output(args: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(args)
    return code, stdout.getvalue(), stderr.getvalue()


def _check_cli(run: Checks, config: matrix.MatrixConfig, root: Path) -> None:
    root.mkdir()
    out = root / "valid"
    args = _cli_args(config, out)
    run.step = "matrix/cli/valid"
    preview, text, error = _cli_output([*args, "--dry-run"])
    run.check(preview == 0 and not error and not out.exists(), "matrix-cli-dry-run", f"exit {preview}")
    emitted, _, error = _cli_output(args)
    run.check(emitted == 0 and not error, "matrix-cli-emits-plan", f"exit {emitted}")
    if preview == emitted == 0:
        payload = json.loads(text)
        run.check(payload["plan_toml"].encode() == (out / "plan.toml").read_bytes(),
                  "matrix-cli-preview-matches-plan", config.family)
    explicit = root / "participants.json"
    explicit.write_text('{"participants":[]}', encoding="utf-8")
    marker = "sk-" + "z" * 20
    metadata = root / f"{marker}.json"
    metadata.write_text('{"each":{}}', encoding="utf-8")
    cases = (("seats", replace(config, k_seats=1)), ("participants", replace(config, roster=explicit)),
             ("roster-metadata", replace(config, roster=metadata)))
    for label, candidate in cases:
        for mode in ("preview", "write"):
            run.step = f"matrix/cli/{mode}/{label}"
            target = root / f"{mode}-{label}"
            args = _cli_args(candidate, target)
            code, stdout, stderr = _cli_output([*args, "--dry-run"] if mode == "preview" else args)
            run.check(code == 3, "matrix-cli-refuses-config", f"exit {code}, expected 3")
            run.check(not target.exists(), "matrix-cli-refusal-writes-nothing", label)
            run.check(marker not in stdout and marker not in stderr, "matrix-cli-no-inline-secrets", label)


def replay(run: Checks, seed: int, root: Path, mutation: str | None = None) -> None:
    assert mutation is None or mutation in MUTATIONS
    root.mkdir(parents=True, exist_ok=True)
    configs = _configs(seed, root)
    for index, config in enumerate(configs):
        case_root = root / f"case-{index}"
        spec, doc, artifacts = _deterministic(run, config, case_root)
        loaded = _check_roundtrip(run, spec, doc, case_root, artifacts)
        _check_conservation(run, spec, doc, loaded, artifacts, mutation)
        _check_isolation(run, config, doc, mutation)
        if index == 0 and mutation is None:
            _check_arm_declarations(run, spec, case_root / "plan", artifacts)
        _check_exec(run, spec, loaded)
        _check_secrets(run, artifacts, mutation)
        _check_triad(run, doc)
    if mutation is None:
        _check_negative(run, configs[0], root / "refusals")
        _check_permutations(run, configs[0], root / "permutations")
        _check_cli(run, configs[0], root / "cli")
