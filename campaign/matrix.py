from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import json
import math
import os
import random
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from campaign import keyenv
from campaign.plan import NAME, SCHEMA, Plan, PlanError, arm_command, base_arm, load, parse
from campaign.report import wrapper_problem
from seatcore.chain import canonical_json, is_sha256_hex, parse_strict_json

MATRIX_SCHEMA = "campaign-pace-matrix/v1"
MAX_SEATS = 64
MAX_TURNS_PER_SEAT = 500
MAX_TOTAL_TURNS = 10_000
MIN_ARM_BUDGET_USD = 0.01
MAX_ARM_BUDGET_USD = 10_000.0
MAX_CAMPAIGN_CAP_USD = 1_000_000.0
DEFAULT_USD_PER_TURN = 0.005
DEFAULT_MIN_SEAT_USD = 0.05
DEFAULT_HARBOR = "~/Developer/harbor-multiagent-muster/.venv/bin/harbor"
DEFAULT_CWD = "~/Developer/eval-lab"
ALLOWED_GUARDS = frozenset({"guard", "guarded", "fenced", "fence", "barrier", "interlock", "lockguard", "claimlock", "verified", "skguard"})
ALLOWED_NAMINGS = frozenset({"muster", "silent"})
ALLOWED_ENVS = frozenset({"docker", "daytona"})
ALLOWED_PROVIDERS = frozenset({"openrouter", "local"})
SCRIPTED_MODELS = frozenset({"oracle", "nop"})
FAMILY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
SECRET_RE = re.compile(r"(?<![A-Za-z0-9])(?:sk-or-v1-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|AKIA[A-Z0-9]{12,})|\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
ROLES = ("S1", "S0k", "Sk", "Sk_guard")
ROLE_KINDS = ("solo", "team")
COMMS_MODES = {"S1": "solo", "S0k": "silent", "Sk": "team", "Sk_guard": "team-guard"}
ROSTER_FILES = ("rosters/solo.json", "rosters/team.json")
MICRO = 1_000_000
MAX_SEED = 2**64
MAX_ATTEMPTS = 100
MAX_CONCURRENCY = 256
MAX_MODEL_CHARS = 256
OPENROUTER_FLOOR_MICRO = 1_000_000
LANE_NAME = "pace"
LOCAL_LIMIT_PROBE = ("python3", "-c", "print('none')")
PROBE_HEAD = "printf 'header = \"Authorization: Bearer%s\"\\n' \" $OPENROUTER_API_KEY\" | curl -q -s -m 30 -K - https://openrouter.ai/api/v1/"
CREDITS_SCRIPT = PROBE_HEAD + "credits | python3 -c 'import json,sys; d=json.load(sys.stdin)[\"data\"]; print(round(d[\"total_credits\"]-d[\"total_usage\"],2))'"
KEY_LIMIT_SCRIPT = PROBE_HEAD + (
    "key | python3 -c 'import json,sys; d=json.load(sys.stdin)[\"data\"]; lim=d[\"limit\"]; eff=(d.get(\"effective_budget\") or {}).get(\"remaining_usd\"); "
    "vals=([d[\"limit_remaining\"]] if lim is not None else [])+([eff] if eff is not None else []); ok=all(type(v) in (int,float) and v==v for v in vals); "
    "ok or sys.exit(1); print(max(0.0, round(min(vals), 4)) if vals else \"none\")'"
)
DESCRIPTION = ("Run one arm of a PACE matrix plan: alone it renders and executes the plan's arm command with no spend ledger; "
               "with --tasks, --attempts, --concurrency and --out it executes muster run with the arm's hashed roster.")


class MatrixError(Exception):
    pass


@dataclass(frozen=True, kw_only=True)
class MatrixConfig:
    family: str
    task_dir: Path
    model: str
    k_seats: int
    max_turns_per_seat: int
    output_root: Path
    state_root: Path
    ledger: Path
    provider: str = "openrouter"
    budget_usd: float | None = None
    guard: bool = True
    naming: str = "muster"
    seed: int = 0
    attempts: int = 1
    concurrency: int = 2
    env: str = "docker"
    key_env: str | None = None
    harbor: Path = Path(DEFAULT_HARBOR)
    cwd: Path = Path(DEFAULT_CWD)
    roster: Path | None = None


@dataclass(frozen=True)
class MatrixArm:
    name: str
    role: str
    tasks: Path
    roster_kind: str
    k_seats: int
    max_turns_per_seat: int
    total_max_turns: int
    budget_micro: int
    per_seat_budget_micro: int


@dataclass(frozen=True)
class MatrixSpec:
    config: MatrixConfig
    arms: tuple[MatrixArm, ...]
    total_turns_budget: int
    arm_budget_micro: int
    per_seat_budget_micro: int
    lane_order: tuple[str, ...]


def has_inline_secret(text: str) -> bool:
    return SECRET_RE.search(text) is not None


def _int_in(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise MatrixError(f"{name} must be an integer from {low} to {high}")
    return value


def _path_text(value: Any, name: str) -> str:
    if not isinstance(value, Path):
        raise MatrixError(f"{name} must be a path")
    text = str(value)
    if not (text.startswith("/") or text.startswith("~/")) or not text.isprintable():
        raise MatrixError(f"{name} {text!r} must be an absolute path or start with ~/")
    if "{" in text or "}" in text:
        raise MatrixError(f"{name} {text!r} must not contain braces")
    if has_inline_secret(text):
        raise MatrixError(f"{name} must not contain credentials")
    return text


def _check_model(config: MatrixConfig) -> None:
    model = config.model
    if (not isinstance(model, str) or not model or len(model) > MAX_MODEL_CHARS or not model.isprintable()
            or any(ch.isspace() for ch in model) or has_inline_secret(model)):
        raise MatrixError("model must be a printable model name without spaces or credentials")
    if config.provider not in ALLOWED_PROVIDERS:
        raise MatrixError(f"provider must be one of {', '.join(sorted(ALLOWED_PROVIDERS))}")
    if config.provider == "openrouter" and model not in SCRIPTED_MODELS and not model.startswith("openrouter/"):
        raise MatrixError("provider openrouter needs a model named openrouter/<vendor>/<model>, oracle or nop")
    if config.key_env is not None and (config.provider != "openrouter" or not keyenv.valid_name(config.key_env)):
        raise MatrixError("key_env needs provider openrouter and a name such as OPENROUTER_KEY_MUSTER")


def _validate_config(config: MatrixConfig) -> None:
    if not isinstance(config, MatrixConfig):
        raise MatrixError("the matrix needs a MatrixConfig")
    if not isinstance(config.family, str) or not FAMILY_RE.fullmatch(config.family):
        raise MatrixError(f"family must match {FAMILY_RE.pattern}")
    _check_model(config)
    if config.naming not in ALLOWED_NAMINGS:
        raise MatrixError(f"naming must be one of {', '.join(sorted(ALLOWED_NAMINGS))}")
    if config.env not in ALLOWED_ENVS:
        raise MatrixError(f"env must be one of {', '.join(sorted(ALLOWED_ENVS))}")
    if type(config.guard) is not bool:
        raise MatrixError("guard must be true or false")
    seats = _int_in(config.k_seats, "k_seats", 2, MAX_SEATS)
    turns = _int_in(config.max_turns_per_seat, "max_turns_per_seat", 1, MAX_TURNS_PER_SEAT)
    if seats * turns > MAX_TOTAL_TURNS:
        raise MatrixError(f"k_seats * max_turns_per_seat is {seats * turns}; the limit is {MAX_TOTAL_TURNS}")
    _int_in(config.seed, "seed", 0, MAX_SEED - 1)
    _int_in(config.attempts, "attempts", 1, MAX_ATTEMPTS)
    _int_in(config.concurrency, "concurrency", 1, MAX_CONCURRENCY)
    for name in ("task_dir", "output_root", "state_root", "ledger", "harbor", "cwd"):
        _path_text(getattr(config, name), name)
    if config.roster is not None:
        _path_text(config.roster, "roster")


def _arm_budget_micro(config: MatrixConfig, total: int) -> int:
    seats = config.k_seats
    if config.budget_usd is None:
        raw = max(total * round(DEFAULT_USD_PER_TURN * MICRO), seats * round(DEFAULT_MIN_SEAT_USD * MICRO))
        budget = -(-raw // seats) * seats
    else:
        value = config.budget_usd
        if (type(value) not in (int, float) or not math.isfinite(value)
                or not MIN_ARM_BUDGET_USD <= value <= MAX_ARM_BUDGET_USD):
            raise MatrixError(f"budget_usd must be a number from {MIN_ARM_BUDGET_USD} to {MAX_ARM_BUDGET_USD}")
        budget = round(value * MICRO)
        if budget % seats:
            raise MatrixError(f"budget_usd must be divisible by {seats} seats at micro-USD precision")
    if not round(MIN_ARM_BUDGET_USD * MICRO) <= budget <= round(MAX_ARM_BUDGET_USD * MICRO):
        raise MatrixError(f"the arm budget {budget} micro-USD is outside the allowed range")
    assert budget % seats == 0 and budget > 0
    return budget


def _arm_names(naming: str, seats: int) -> dict[str, str]:
    if naming == "silent":
        return {"S1": "solo", "S0k": "silent", "Sk": "team", "Sk_guard": "team-guard"}
    return {"S1": f"solo-x{seats}", "S0k": f"indep-{seats}", "Sk": f"team-{seats}", "Sk_guard": f"team-{seats}-guard"}


def _conditions(task_dir: Path, seats: int) -> dict[str, str]:
    base = Path(os.path.expanduser(str(task_dir)))
    found = [word for word in sorted(ALLOWED_GUARDS) if (base / f"team-{seats}-{word}").is_dir()]
    if len(found) > 1:
        raise MatrixError(f"{task_dir} has several guard conditions: {', '.join(found)}")
    guard = found[0] if found else "guard"
    return {"S1": f"solo-x{seats}", "S0k": f"indep-{seats}", "Sk": f"team-{seats}", "Sk_guard": f"team-{seats}-{guard}"}


def validate_matrix_arms(arms: Sequence[MatrixArm]) -> None:
    if not 3 <= len(arms) <= len(ROLES):
        raise MatrixError(f"a matrix has 3 or {len(ROLES)} arms")
    names = [arm.name for arm in arms]
    roles = [arm.role for arm in arms]
    if len(set(names)) != len(names):
        raise MatrixError("matrix arm names must be unique")
    if len(set(roles)) != len(roles) or not set(roles) <= set(ROLES) or not set(ROLES[:3]) <= set(roles):
        raise MatrixError("matrix arms need the roles S1, S0k and Sk once each, and Sk_guard at most once")
    for arm in arms:
        if not NAME.fullmatch(arm.name):
            raise MatrixError(f"arm name {arm.name!r} must match {NAME.pattern}")
        solo = arm.role == "S1"
        if arm.roster_kind != ("solo" if solo else "team") or (arm.k_seats == 1) != solo or arm.k_seats < 1:
            raise MatrixError(f"arm {arm.name} has a seat count or roster that does not fit its role {arm.role}")
        if arm.k_seats * arm.max_turns_per_seat != arm.total_max_turns or arm.total_max_turns > MAX_TOTAL_TURNS:
            raise MatrixError(f"arm {arm.name} seats times turns is not its total_max_turns")
        if arm.per_seat_budget_micro * arm.k_seats != arm.budget_micro or arm.budget_micro <= 0:
            raise MatrixError(f"arm {arm.name} per-seat budget times seats is not its budget")
    if len({arm.total_max_turns for arm in arms}) != 1:
        raise MatrixError("matrix arms must share one total_max_turns")
    if len({arm.budget_micro for arm in arms}) != 1:
        raise MatrixError("matrix arms must share one budget_micro")


def build_matrix(config: MatrixConfig) -> MatrixSpec:
    _validate_config(config)
    seats = config.k_seats
    total = seats * config.max_turns_per_seat
    budget = _arm_budget_micro(config, total)
    names = _arm_names(config.naming, seats)
    conditions = _conditions(config.task_dir, seats)
    roles = ROLES if config.guard else ROLES[:3]
    arms = []
    for role in roles:
        arm_seats = 1 if role == "S1" else seats
        arms.append(MatrixArm(
            name=names[role], role=role, tasks=config.task_dir / conditions[role],
            roster_kind="solo" if role == "S1" else "team", k_seats=arm_seats,
            max_turns_per_seat=total // arm_seats, total_max_turns=total, budget_micro=budget,
            per_seat_budget_micro=budget // arm_seats,
        ))
    validate_matrix_arms(arms)
    order = [arm.name for arm in arms]
    random.Random(config.seed).shuffle(order)
    return MatrixSpec(
        config=config, arms=tuple(arms), total_turns_budget=total, arm_budget_micro=budget,
        per_seat_budget_micro=budget // seats, lane_order=tuple(order),
    )


def isolation_for(role: str, provider: str) -> dict[str, Any]:
    assert role in ROLES and provider in ALLOWED_PROVIDERS
    sealed = role in ("S1", "S0k")
    doc: dict[str, Any] = {
        "channel": not sealed, "channel_sealed": sealed, "silent": role == "S0k", "comms_mode": COMMS_MODES[role],
        "requires_channel": not sealed, "direct_messages": not sealed, "inbox_enabled": not sealed,
        "notices_enabled": not sealed, "allow_push": False, "push_enabled": False, "git_push": False,
        "agent_network_mode": "no-network", "allow_internet": False, "allow_unenforced_network": False,
        "verifier_environment_mode": "separate", "budget_enforced": True,
        "model_upstream": "local" if provider == "local" else "api",
    }
    return doc | ({"guard": True} if role == "Sk_guard" else {})


def _arm_dict(arm: MatrixArm, provider: str) -> dict[str, Any]:
    return {"name": arm.name, "role": arm.role, "tasks": str(arm.tasks), "roster_kind": arm.roster_kind,
            "k_seats": arm.k_seats, "max_turns_per_seat": arm.max_turns_per_seat, "total_max_turns": arm.total_max_turns,
            "budget_micro": arm.budget_micro, "per_seat_budget_micro": arm.per_seat_budget_micro,
            "roster": f"rosters/{arm.roster_kind}.json", "isolation": isolation_for(arm.role, provider)}


def _lock_digest(body: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def _ordered_arms(arms: Sequence[MatrixArm]) -> tuple[MatrixArm, ...]:
    return tuple(sorted(arms, key=lambda arm: (ROLES.index(arm.role), arm.name)))


def matrix_to_dict(spec: MatrixSpec, *, artifacts: Mapping[str, str] | None = None) -> dict[str, Any]:
    config, hashes = spec.config, dict(sorted((artifacts or {}).items()))
    if not all(isinstance(key, str) and is_sha256_hex(value) for key, value in hashes.items()):
        raise MatrixError("matrix artifacts must map file names to sha256 hex digests")
    arms = _ordered_arms(spec.arms)
    body: dict[str, Any] = {
        "schema": MATRIX_SCHEMA, "plan_schema": SCHEMA, "family": config.family, "model": config.model,
        "provider": config.provider, "naming": config.naming, "guard": config.guard, "seed": config.seed,
        "k_seats": config.k_seats, "max_turns_per_seat": config.max_turns_per_seat,
        "total_turns_budget": spec.total_turns_budget, "arm_budget_micro": spec.arm_budget_micro,
        "per_seat_budget_micro": spec.per_seat_budget_micro,
        "budget_usd": None if config.budget_usd is None else float(config.budget_usd),
        "attempts": config.attempts, "concurrency": config.concurrency, "env": config.env,
        "key_env": config.key_env, "task_dir": str(config.task_dir), "harbor": str(config.harbor),
        "cwd": str(config.cwd), "output_root": str(config.output_root), "state_root": str(config.state_root),
        "ledger": str(config.ledger), "roster_base": None if config.roster is None else str(config.roster),
        "lane_order": list(spec.lane_order), "strict_isolation": True,
        "arms": [_arm_dict(arm, config.provider) for arm in arms], "artifacts": hashes,
    }
    body["matrix_lock_digest"] = _lock_digest(body)
    return body


def verify_matrix_lock_digest(doc: Mapping[str, Any]) -> bool:
    if not isinstance(doc, Mapping) or doc.get("schema") != MATRIX_SCHEMA:
        return False
    claimed = doc.get("matrix_lock_digest")
    if not is_sha256_hex(claimed):
        return False
    assert isinstance(claimed, str)
    body = {key: value for key, value in doc.items() if key != "matrix_lock_digest"}
    try:
        actual = _lock_digest(body)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(claimed, actual)


def _base_each(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"name": "terminus-2"}
    try:
        text = Path(os.path.expanduser(str(path))).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise MatrixError(f"cannot read the base roster {path}: {error}") from error
    if has_inline_secret(text):
        raise MatrixError(f"the base roster {path} holds a credential")
    try:
        data = parse_strict_json(text)
    except ValueError as error:
        raise MatrixError(f"the base roster {path} is not strict JSON: {error}") from error
    each = data.get("each") if isinstance(data, dict) else None
    if not isinstance(each, dict) or "seat" in each or "participants" in data:
        raise MatrixError(f'the base roster {path} must be {{"each": {{...}}}} without "seat"')
    return each


def build_roster_payload(spec: MatrixSpec, role_kind: str) -> dict[str, Any]:
    if role_kind not in ROLE_KINDS:
        raise MatrixError(f"roster kind must be one of {', '.join(ROLE_KINDS)}")
    config = spec.config
    max_turns = spec.total_turns_budget if role_kind == "solo" else config.max_turns_per_seat
    about = f"PACE matrix {config.family} {role_kind} roster for {config.model}, max_turns {max_turns} per seat"
    if config.model in SCRIPTED_MODELS:
        return {"about": about, "each": {"name": config.model}}
    each = dict(_base_each(config.roster))
    kwargs = each.get("kwargs", {})
    if not isinstance(kwargs, dict):
        raise MatrixError("the base roster each.kwargs must be an object")
    each["kwargs"] = {"suppress_max_turns_warning": True, "record_terminal_session": False, **kwargs, "max_turns": max_turns}
    each["model_name"] = config.model
    if not each.get("name") and not each.get("import_path"):
        each["name"] = "terminus-2"
    each.pop("model_api_key_name", None)
    if config.provider == "openrouter":
        each["model_api_key_name"] = keyenv.API_KEY
    payload = {"about": about, "each": each}
    if has_inline_secret(canonical_json(payload)):
        raise MatrixError("the roster would hold a credential")
    return payload


def _q(text: str) -> str:
    return json.dumps(text, ensure_ascii=True)


def _qlist(items: Sequence[str]) -> str:
    return "[" + ", ".join(_q(item) for item in items) + "]"


def _usd(micro: int) -> str:
    assert micro >= 0
    return f"{micro // MICRO}.{micro % MICRO:06d}"


def _out_dir(out_dir: Path) -> Path:
    if not isinstance(out_dir, Path):
        raise MatrixError("the output folder must be a path")
    full = Path(os.path.abspath(os.path.expanduser(str(out_dir))))
    _path_text(full, "output folder")
    return full


def _head_lines(spec: MatrixSpec, out: Path) -> list[str]:
    config = spec.config
    plan_id = f"pace-{config.family.lower().replace('_', '-')[:32]}-k{config.k_seats}-t{config.max_turns_per_seat}"
    prefix = ["keys", "run", "--"] if config.provider == "openrouter" else []
    argv = [*prefix, "uv", "run", "--no-sync", "python", "-m", "campaign.matrix", str(out / "plan.toml"),
            "--exec-arm", "{arm}", "--tasks", "{tasks}", "--attempts", "{attempts}", "--concurrency", "{concurrency}", "--out", "{out}"]
    return [f"schema = {_q(SCHEMA)}", f"id = {_q(plan_id)}", f"output_root = {_q(str(config.output_root))}",
            f"state_root = {_q(str(config.state_root))}", f"max_trials_at_once = {config.concurrency}", "",
            "[command]", f"argv = {_qlist(argv)}", f"cwd = {_q(str(config.cwd))}",
            'env = { MUSTER_HARBOR = "{harbor}", PYTHONDONTWRITEBYTECODE = "1" }', "",
            "[harbor]", f"program = {_q(str(config.harbor))}", f"run_args = {_qlist(['--env', config.env])}", ""]


def _money_lines(spec: MatrixSpec) -> list[str]:
    config = spec.config
    cap = spec.arm_budget_micro * len(spec.arms)
    if cap > round(MAX_CAMPAIGN_CAP_USD * MICRO):
        raise MatrixError(f"the campaign cap {_usd(cap)} USD is above {MAX_CAMPAIGN_CAP_USD} USD")
    unknown = min(max(spec.per_seat_budget_micro, 100), 1_000 * MICRO)
    lines = ["[money]", f"provider = {_q(config.provider)}"]
    if config.provider == "local":
        lines += [f"probe = {_qlist(['python3', '-c', f'print({_usd(2 * cap)})'])}",
                  f"key_limit_probe = {_qlist(LOCAL_LIMIT_PROBE)}", "floor_usd = 0.0"]
    else:
        lines.append(f"probe = {_qlist(['keys', 'run', '--', 'sh', '-c', CREDITS_SCRIPT])}")
        lines.append(f"key_limit_probe = {_qlist(['keys', 'run', '--', 'sh', '-c', KEY_LIMIT_SCRIPT])}"
                     if config.key_env is None else f"key_env = {_q(config.key_env)}")
        lines.append(f"floor_usd = {_usd(OPENROUTER_FLOOR_MICRO)}")
    return [*lines, "probe_timeout_seconds = 60", f"cap_usd = {_usd(cap)}", f"cap_roots = {_qlist([str(config.output_root)])}",
            f"unknown_seat_usd = {_usd(unknown)}", f"expected_seats = {config.k_seats}", "free_models = []", f"ledger = {_q(str(config.ledger))}", ""]


def _tail_lines(spec: MatrixSpec) -> list[str]:
    config = spec.config
    lines = ["[watch]", "poll_seconds = 15", "max_arm_minutes = 180", "stop_grace_seconds = 180",
             f"stop_file = {_q(str(config.state_root / 'STOP'))}", "no_reward_streak = 5", ""]
    for arm in _ordered_arms(spec.arms):
        budget = _usd(arm.budget_micro)
        lines += ["[[arms]]", f"name = {_q(arm.name)}", f"tasks = {_q(str(arm.tasks))}", f"attempts = {config.attempts}",
                  f"reserve_usd = {budget}", f"rerun_reserve_usd = {budget}", f"expected_usd = {budget}", ""]
    return [*lines, "[[lanes]]", f"name = {_q(LANE_NAME)}", f"concurrency = {config.concurrency}", f"arms = {_qlist(spec.lane_order)}"]


def render_plan_toml(spec: MatrixSpec, out_dir: Path) -> str:
    validate_matrix_arms(spec.arms)
    out = _out_dir(out_dir)
    text = "\n".join([*_head_lines(spec, out), *_money_lines(spec), *_tail_lines(spec)]) + "\n"
    if has_inline_secret(text):
        raise MatrixError("the plan would hold a credential")
    try:
        plan = parse(text.encode("utf-8"), out / "plan.toml")
    except PlanError as error:
        raise MatrixError(f"the generated plan is invalid: {error}") from error
    problem = wrapper_problem(plan.argv)
    if problem:
        raise MatrixError(problem)
    assert tuple(arm.name for arm in plan.arms) == tuple(arm.name for arm in _ordered_arms(spec.arms))
    return text


def _json_text(value: Any) -> str:
    canonical_json(value)
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _write_atomic(path: Path, text: str) -> None:
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(temp, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _check_writable_tree(out: Path) -> None:
    for node in (out, out / "rosters"):
        if os.path.lexists(node) and (os.path.islink(node) or not os.path.isdir(node)):
            raise MatrixError(f"cannot write the matrix in {out}: {node.name} is not a directory")
    for name in (*ROSTER_FILES, "matrix.json", "plan.toml"):
        target = out / name
        if os.path.lexists(target) and (os.path.islink(target) or os.path.isdir(target)):
            raise MatrixError(f"cannot write the matrix in {out}: {name} is not a regular file")


def render_matrix_artifacts(config: MatrixConfig, out_dir: Path) -> tuple[dict[str, Any], dict[str, str]]:
    spec, out = build_matrix(config), _out_dir(out_dir)
    files = {f"rosters/{kind}.json": _json_text(build_roster_payload(spec, kind)) for kind in ROLE_KINDS}
    files["plan.toml"] = render_plan_toml(spec, out)
    doc = matrix_to_dict(spec, artifacts={n: hashlib.sha256(t.encode("utf-8")).hexdigest() for n, t in files.items()})
    files["matrix.json"] = _json_text(doc)
    if any(has_inline_secret(text) for text in files.values()):
        raise MatrixError("a matrix artifact would hold a credential")
    return doc, files


def read_matrix(path: Path) -> dict[str, Any]:
    try:
        doc = parse_strict_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as error:
        raise MatrixError(f"cannot read valid matrix {path}: {error}") from error
    if not isinstance(doc, dict) or not verify_matrix_lock_digest(doc):
        raise MatrixError(f"the matrix {path} fails its lock digest")
    return doc


def write_matrix_plan(config: MatrixConfig, out_dir: Path) -> dict[str, Any]:
    doc, files = render_matrix_artifacts(config, out_dir)
    out = _out_dir(out_dir)
    _check_writable_tree(out)
    try:
        (out / "rosters").mkdir(parents=True, exist_ok=True)
        for name in (*ROSTER_FILES, "matrix.json", "plan.toml"):
            _write_atomic(out / name, files[name])
    except OSError as error:
        raise MatrixError(f"cannot write the matrix in {out}: {error.strerror}") from error
    if load(out / "plan.toml").sha256 != doc["artifacts"]["plan.toml"]:
        raise MatrixError(f"{out / 'plan.toml'} changed while it was written")
    if read_matrix(out / "matrix.json") != doc:
        raise MatrixError(f"{out / 'matrix.json'} changed while it was written")
    return doc


def _exec_command(plan: Plan, arm_name: str) -> tuple[list[str], dict[str, str]]:
    if arm_name not in {arm.name for arm in plan.arms}:
        raise MatrixError(f"the plan has no arm {arm_name!r}")
    arm = plan.arm(arm_name)
    return arm_command(plan, arm_name, arm.tasks, arm.attempts, plan.lane_of(arm_name).concurrency)


def resolve_exec_arm_argv(plan: Plan, arm_name: str) -> list[str]:
    argv, _ = _exec_command(plan, arm_name)
    assert argv
    return argv


def _ensure_wrapper(plan: Plan) -> None:
    path, text = plan.wrapper_path(), plan.wrapper_text()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(path, text)
        path.chmod(0o755)
    if path.read_text(encoding="utf-8") != text:
        raise MatrixError(f"{path} differs from the plan")


def route_exec_arm_argv(plan: Plan, arm_name: str, tasks: str, attempts: str, concurrency: str, out: str) -> list[str]:
    folder = plan.path.parent
    doc, base = read_matrix(folder / "matrix.json"), base_arm(arm_name)
    artifacts, arms = doc.get("artifacts"), doc.get("arms")
    if not isinstance(artifacts, dict) or artifacts.get("plan.toml") != plan.sha256:
        raise MatrixError(f"{plan.path} does not match {folder / 'matrix.json'}")
    found = [arm for arm in arms if isinstance(arm, dict) and arm.get("name") == base] if isinstance(arms, list) else []
    if len(found) != 1 or base not in {arm.name for arm in plan.arms}:
        raise MatrixError(f"the matrix has no arm {base!r}")
    name = found[0].get("roster")
    if name not in ROSTER_FILES:
        raise MatrixError(f"the matrix arm {base} names no generated roster")
    roster = folder / str(name)
    try:
        digest = hashlib.sha256(roster.read_bytes()).hexdigest()
    except OSError as error:
        raise MatrixError(f"cannot read the roster {roster}: {error.strerror}") from error
    if digest != artifacts.get(name):
        raise MatrixError(f"{roster} does not match its matrix digest")
    return [sys.executable, "-m", "muster", "run", tasks, "--roster", str(roster),
            "--attempts", attempts, "--concurrency", concurrency, "--out", out]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m campaign.matrix", description=DESCRIPTION)
    parser.add_argument("plan", type=Path, help="the plan.toml written by campaign matrix")
    parser.add_argument("--exec-arm", required=True, metavar="NAME", help="the arm to execute")
    for flag in ("--tasks", "--attempts", "--concurrency", "--out"):
        parser.add_argument(flag, help="given by the campaign runner")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    routed = (args.tasks, args.attempts, args.concurrency, args.out)
    try:
        if all(value is None for value in routed):
            plan = load(args.plan)
            command, env = _exec_command(plan, args.exec_arm)
            _ensure_wrapper(plan)
            os.environ.update(env)
            os.chdir(plan.cwd)
        elif any(value is None for value in routed):
            raise MatrixError("--tasks, --attempts, --concurrency and --out go together")
        else:
            command = route_exec_arm_argv(load(args.plan), args.exec_arm, args.tasks, args.attempts, args.concurrency, args.out)
        os.execvp(command[0], command)
    except (MatrixError, PlanError, OSError) as error:
        sys.stderr.write(f"campaign: matrix: {error}\n")
        return 3
    return 3


if __name__ == "__main__":
    sys.exit(main())
