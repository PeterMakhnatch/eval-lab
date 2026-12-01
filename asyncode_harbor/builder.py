from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .schema import (
    ISOLATION_PROFILES,
    PROTOCOLS,
    Assignment,
    Task,
    bundle_payload,
    seat_assignments,
)
from .templates import hub_source, test_script, verifier_source

BASE_IMAGE = "python:3.12.11-slim"
TOKEN_SEED = "asyncode-harbor-seat-auth-v1"
SOURCE_NAME = "AsynCodeBench"
SOURCE_RELEASE = "v0.4.2"
SOURCE_REPOSITORY = "https://github.com/KaituoZhang/AsynCodeBench"
SEAT_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?::[A-Za-z0-9_-]+)*")
DOCKERIGNORE = "**/__pycache__\n*.pyc\n*.pyo\n**/.git\n**/.env*\n**/*.pem\n**/*.key\n**/tests\n**/solution\n**/hidden\n.DS_Store\n"


def _json_text(value: object) -> str:
    return json.dumps(
        value,
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
    ) + "\n"


def _toml_scalar(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"unsupported TOML scalar: {type(value).__name__}")


def _toml_value(value: object) -> str:
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_scalar(item) for item in value) + "]"
    return _toml_scalar(value)


def _seat_image(task: Task) -> str:
    if task.fixture:
        return BASE_IMAGE
    image = task.image
    if "@sha256:" not in image or image.endswith("@sha256:"):
        raise ValueError("real task seats require an immutable image@sha256:digest reference")
    return image


def _runtime_root(task: Task) -> str:
    root = task.runtime_root
    if not root.startswith("/") or "\n" in root or "\r" in root or " " in root:
        raise ValueError("runtime_root must be an absolute path without whitespace")
    if ".." in root.split("/"):
        raise ValueError("runtime_root cannot contain parent traversal")
    return root.rstrip("/") or "/"


def _seats(task: Task, protocol: str) -> list[tuple[str, Assignment]]:
    assignments = list(seat_assignments(task.scenario(protocol)))
    if protocol == "single":
        if len(assignments) != 1:
            raise ValueError("single protocol requires exactly one assignment")
        return [("solo", assignments[0])]
    seats = [(assignment.agent_id, assignment) for assignment in assignments]
    names = [name for name, _ in seats]
    if not names or len(names) > 64 or len(set(names)) != len(names):
        raise ValueError("seat names must be nonempty, distinct, and bounded to 64")
    for name in names:
        if not SEAT_NAME.fullmatch(name) or name == "main":
            raise ValueError(f"invalid seat name: {name!r}")
    if protocol in ("caid_manager", "async_manager") and "manager" not in names:
        raise ValueError("manager protocols require a manager seat")
    return sorted(seats, key=lambda item: item[0])


def _seat_tokens(
    task: Task, seated: list[tuple[str, Assignment]], protocol: str, isolation: str
) -> dict[str, str]:
    tokens = {}
    for service, _ in seated:
        material = f"{TOKEN_SEED}|{task.task_id}|{protocol}|{isolation}|{service}"
        tokens[service] = "ah-" + hashlib.sha256(material.encode()).hexdigest()[:40]
    assert len(tokens) == len(seated)
    return tokens


def _seat_compose(service: str, assignment: Assignment, root: str, token: str) -> list[str]:
    return [
        f"  {service}:",
        "    build:",
        "      context: ./seat",
        "      dockerfile: Dockerfile",
        f"    working_dir: {_toml_value(root)}",
        '    command: ["sleep", "infinity"]',
        "    init: true",
        "    depends_on:",
        "      main:",
        "        condition: service_healthy",
        "    networks:",
        f"      {service}-world:",
        "    environment:",
        f"      SEAT: {_toml_value(service)}",
        f"      SEAT_AGENT: {_toml_value(assignment.agent_id)}",
        f"      SEAT_TOKEN: {_toml_value(token)}",
        '      WORLD: "http://world:8000"',
    ]


def _main_dockerfile() -> str:
    return (
        f"FROM {BASE_IMAGE}\n"
        "ENV ASYNCODE_LOG_MODE=1777\n"
        "WORKDIR /world\n"
        "COPY hub/async_hub.py /world/async_hub.py\n"
        "COPY task.json /world/task.json\n"
        "RUN mkdir -p /logs /logs/world \\\n"
        "    && chmod \"$ASYNCODE_LOG_MODE\" /logs /logs/world \\\n"
        "    && chmod +t /logs /logs/world\n"
    )


def _seat_dockerfile(task: Task) -> str:
    root = _runtime_root(task)
    lines = [
        f"FROM {_seat_image(task)}",
        "ENV ASYNCODE_LOG_MODE=1777",
        f"WORKDIR {root}",
        "RUN mkdir -p /logs /logs/world \\",
        "    && chmod \"$ASYNCODE_LOG_MODE\" /logs /logs/world \\",
        "    && chmod +t /logs /logs/world",
    ]
    if task.fixture:
        result_path = f"{root}/result.txt" if root != "/" else "/result.txt"
        lines.append(f"RUN printf 'pending\\n' > {result_path}")
    return "\n".join(lines) + "\n"


def _tests_dockerfile() -> str:
    return (
        f"FROM {BASE_IMAGE}\n"
        "ENV ASYNCODE_LOG_MODE=1777\n"
        "WORKDIR /tests\n"
        "COPY verify_async.py /tests/verify_async.py\n"
        "COPY test.sh /tests/test.sh\n"
        "COPY task.json /tests/task.json\n"
        "RUN mkdir -p /logs /logs/world /logs/verifier \\\n"
        "    && chmod \"$ASYNCODE_LOG_MODE\" /logs /logs/world /logs/verifier \\\n"
        "    && chmod +t /logs /logs/world /logs/verifier \\\n"
        "    && chmod +x /tests/test.sh\n"
    )


def task_name(task: Task, protocol: str, isolation: str) -> str:
    assert protocol in PROTOCOLS and isolation in ISOLATION_PROFILES
    if len(task.task_id) > 128 or not TASK_ID.fullmatch(task.task_id):
        raise ValueError(f"task_id cannot form a Harbor task name: {task.task_id!r}")
    name = f"asyncode/{task.task_id.replace(':', '.')}.{protocol}.{isolation}"
    assert ".." not in name and name.count("/") == 1
    return name


def _task_toml(task: Task, protocol: str, isolation: str, seats: list[str]) -> str:
    scenario = task.scenario(protocol)
    strict = isolation == "strict-separate"
    metadata = {
        "family": "asyncodebench",
        "fixture": task.fixture,
        "isolation_profile": isolation,
        "protocol": protocol,
        "release": SOURCE_RELEASE,
        "repository": task.repository,
        "scenario_id": scenario.scenario_id,
        "source_task_id": task.source_task_id,
        "task_id": task.task_id,
    }
    lines = [
        'schema_version = "1.4"',
        'artifacts = ["/logs/verifier/reward.json", "/logs/verifier/metrics.json", "/logs/world/events.jsonl"]',
        "",
        "[task]",
        f"name = {_toml_value(task_name(task, protocol, isolation))}",
        f"description = {_toml_value(f'{SOURCE_NAME} {task.task_id}: {protocol}, {isolation}')}",
        'version = "0.4.2"',
        'keywords = ["asyncodebench", "multi-agent", "dependency-aware"]',
        "",
        "[metadata]",
    ]
    lines.extend(f"{key} = {_toml_value(metadata[key])}" for key in sorted(metadata))
    lines += [
        "",
        "[agent]",
        f"timeout_sec = {float(scenario.budget.wall_clock_seconds)!r}",
        f"network_mode = {_toml_value('no-network' if strict else 'public')}",
        f"allow_internet = {'false' if strict else 'true'}",
        "budget_enforced = true",
        f"allow_unenforced_network = {'false' if strict else 'true'}",
        "",
        "[verifier]",
        "timeout_sec = 120.0",
    ]
    if strict:
        lines += [
            'environment_mode = "separate"',
            'network_mode = "no-network"',
            "allow_internet = false",
        ]
    lines += [
        "",
        "[environment]",
        "build_timeout_sec = 600.0",
        "",
        "[environment.env]",
        'COMPOSE_BAKE = "false"',
    ]
    lines += ["", "[verifier.env]", f"ASYNCODE_WORKSPACE = {_toml_value(_runtime_root(task))}"]
    for seat in seats:
        lines += ["", f"[agents.{seat}]"]
    return "\n".join(lines) + "\n"


def _compose(seated: list[tuple[str, Assignment]], task: Task, protocol: str, isolation: str) -> str:
    root = _runtime_root(task)
    seats = [service for service, _ in seated]
    tokens = _seat_tokens(task, seated, protocol, isolation)
    token_config = json.dumps({token: service for service, token in tokens.items()}, sort_keys=True, separators=(",", ":"))
    agent_config = json.dumps({service: assignment.agent_id for service, assignment in seated}, sort_keys=True, separators=(",", ":"))
    lines = [
        "services:",
        "  main:",
        "    build:",
        "      context: .",
        "      dockerfile: Dockerfile",
        '    command: ["python3", "/world/async_hub.py"]',
        "    environment:",
        '      ASYNCODE_LOG_DIR: "/logs/world"',
        f"      SEAT_TOKENS: {_toml_value(token_config)}",
        f"      SEAT_AGENTS: {_toml_value(agent_config)}",
        "    networks:",
    ]
    for seat in seats:
        lines += [f"      {seat}-world:", "        aliases: [world]"]
    lines += [
        "    healthcheck:",
        '      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen(\'http://127.0.0.1:8000/health\', timeout=2)"]',
        "      interval: 2s",
        "      timeout: 5s",
        "      retries: 15",
        "      start_period: 2s",
    ]
    for service, assignment in seated:
        lines += _seat_compose(service, assignment, root, tokens[service])
    lines += ["", "networks:"]
    for seat in seats:
        lines += [f"  {seat}-world:", "    internal: true"]
    return "\n".join(lines) + "\n"


def _messaging_rule(protocol: str) -> str:
    if protocol in ("single", "async_private"):
        return "All message sends are rejected."
    if protocol == "serial_specialists":
        return "Only the next producer-to-consumer handoff is allowed, and only after the sender has completed."
    return "Specialists may exchange messages with the manager only; peer-to-peer sends are rejected."


def _instruction(task: Task, protocol: str, isolation: str, seat: str, assignment: Assignment) -> str:
    scenario = task.scenario(protocol)
    budget = scenario.budget
    root = _runtime_root(task)
    writable = ", ".join(f"`{path}`" for path in assignment.writable_paths) or "none"
    targets = ", ".join(f"`{path}`" for path in assignment.primary_test_targets) or "none"
    lines = [
        f"# Assignment: {seat}",
        "",
        f"Task: `{task.task_id}`",
        f"Source task: `{task.source_task_id}`",
        f"Repository: `{task.repository}`",
        f"Scenario: `{scenario.scenario_id}`",
        f"Protocol: `{protocol}`",
        f"Isolation: `{isolation}`",
        f"Role: `{assignment.role}`",
        f"Subproblem: `{assignment.subproblem_id}`",
        f"Workspace: `{root}`",
        f"Writable paths: {writable}",
        f"Primary test targets: {targets}",
        "",
        "## Problem statement",
        "",
        task.problem_statement.strip(),
        "",
        "## Budgets",
        "",
        f"Tokens: {budget.tokens}",
        f"Turns: {budget.turns}",
        f"Tests: {budget.tests}",
        f"Wall clock: {budget.wall_clock_seconds} seconds",
    ]
    for name in ("manager_tokens", "manager_turns", "manager_event_turns", "manager_active_seconds_total"):
        value = getattr(budget, name)
        if value is not None:
            lines.append(f"{name.replace('_', ' ').capitalize()}: {value}")
    lines += [
        "",
        "## Messaging",
        "",
        _messaging_rule(protocol),
        "The hub inbox exposes only messages addressed exactly to your seat.",
        "",
        "## Repository rule",
        "",
        "Every git invocation must include `-c core.hooksPath=/dev/null` immediately after `git`.",
    ]
    if task.fixture:
        lines += [
            "",
            "## Required result",
            "",
            f"Replace the initial `pending` contents of `{root}/result.txt` with `resolved`.",
        ]
    return "\n".join(lines) + "\n"


def _notice() -> dict[str, object]:
    return {
        "attribution": f"Generated from {SOURCE_NAME} {SOURCE_RELEASE}, licensed under Apache-2.0.",
        "license": "Apache-2.0",
        "license_url": "https://www.apache.org/licenses/LICENSE-2.0",
        "project": SOURCE_NAME,
        "release": SOURCE_RELEASE,
        "repository": SOURCE_REPOSITORY,
    }


def _bundle_files(task: Task, protocol: str, isolation: str) -> tuple[dict[str, str], list[str]]:
    seated = _seats(task, protocol)
    seats = [name for name, _ in seated]
    config = bundle_payload(task, task.scenario(protocol))
    config["isolation_profile"] = isolation
    config_text = _json_text(config)
    files = {
        "task.toml": _task_toml(task, protocol, isolation, seats),
        "environment/docker-compose.yaml": _compose(seated, task, protocol, isolation),
        "environment/Dockerfile": _main_dockerfile(),
        "environment/seat/Dockerfile": _seat_dockerfile(task),
        "environment/hub/async_hub.py": hub_source(),
        "environment/task.json": config_text,
        "tests/verify_async.py": verifier_source(),
        "tests/test.sh": test_script(),
        "tests/task.json": config_text,
        "environment/.dockerignore": DOCKERIGNORE,
        "environment/seat/.dockerignore": DOCKERIGNORE,
        "tests/.dockerignore": DOCKERIGNORE,
        "NOTICE.json": _json_text(_notice()),
    }
    for seat, assignment in seated:
        files[f"instructions/{seat}.md"] = _instruction(task, protocol, isolation, seat, assignment)
    if isolation == "strict-separate":
        files["tests/Dockerfile"] = _tests_dockerfile()
    if len(files) > 96:
        raise ValueError("bundle exceeds the 96-file generation bound")
    return files, seats


def _check_destination(out: Path) -> None:
    if out.exists():
        if not out.is_dir():
            raise ValueError("output path exists and is not a directory")
        if next(out.iterdir(), None) is not None:
            raise ValueError("output directory must be new or empty")


def generate_bundle(task: Task, protocol: str, isolation_profile: str, out: str | Path) -> dict:
    if protocol not in PROTOCOLS:
        raise ValueError(f"unknown protocol: {protocol!r}")
    if isolation_profile not in ISOLATION_PROFILES:
        raise ValueError(f"unknown isolation profile: {isolation_profile!r}")
    destination = Path(out)
    _check_destination(destination)
    scenario = task.scenario(protocol)
    if scenario.protocol != protocol:
        raise ValueError("scenario protocol does not match the requested protocol")
    files, seats = _bundle_files(task, protocol, isolation_profile)
    manifest = {
        "schema_version": "asyncode-harbor-generation-v1",
        "protocol": protocol,
        "isolation_profile": isolation_profile,
        "task_id": task.task_id,
        "source_task_id": task.source_task_id,
        "repository": task.repository,
        "fixture": task.fixture,
        "source": {
            "project": SOURCE_NAME,
            "release": SOURCE_RELEASE,
            "repository": SOURCE_REPOSITORY,
        },
        "seats": seats,
        "sha256": {
            path: hashlib.sha256(files[path].encode("utf-8")).hexdigest()
            for path in sorted(files)
        },
    }
    files["generation_manifest.json"] = _json_text(manifest)
    destination.mkdir(parents=True, exist_ok=True)
    for relative in sorted(files):
        path = destination / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(files[relative], encoding="utf-8", newline="\n")
    (destination / "tests/test.sh").chmod(0o755)
    return manifest
