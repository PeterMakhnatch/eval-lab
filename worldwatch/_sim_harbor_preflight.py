from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from random import Random
from unittest.mock import patch

from worldwatch._sim_cases import SimRun
from worldwatch.model import InputError, canonical_json
from worldwatch.preflight import run_preflight
from worldwatch.render import render_preflight

_STEP = "s11/preflight-strict"
_DI = "**/__pycache__\n*.pyc\n**/.git\n**/.env*\n**/*.pem\n**/*.key\n**/tests\n**/solution\n**/hidden\n"
_RULES = (
    "strict-verifier-not-separate",
    "strict-compose-hardening",
    "strict-dockerfile-leak",
    "strict-agent-network-open",
    "strict-compose-network-leak",
    "strict-worktree-escape",
    "strict-dockerignore-hygiene",
    "strict-secret-leak",
    "strict-git-hook-guard",
    "strict-silent-push-open",
    "strict-process-guard",
    "strict-missing-timeout",
    "strict-main-seat-forbidden",
    "strict-missing-seat-instruction",
    "strict-unpinned-base-image",
    "strict-coord-guard",
)


def _write_hardened_task(task_dir: Path) -> None:
    for sub in ("environment/seat", "environment/world", "tests", "solution", "instructions"):
        (task_dir / sub).mkdir(parents=True, exist_ok=True)
    toml = [
        'schema_version = "1.4"',
        'artifacts = ["/logs/world/events.jsonl"]',
        "[task]",
        'name = "synth/strict-i01"',
        "[metadata]",
        'family = "strict_synth"',
        'condition = "channel"',
        "instance = 1",
        'comms_mode = "channel"',
        "allow_push = false",
        "[verifier]",
        "timeout_sec = 120.0",
        'environment_mode = "separate"',
        'network_mode = "no-network"',
        "[agent]",
        "timeout_sec = 600.0",
        'network_mode = "no-network"',
        "[environment]",
        "build_timeout_sec = 600.0",
        "[environment.env]",
        'COMPOSE_BAKE = "false"',
        "[agents.p1]",
        "timeout_sec = 600.0",
    ]
    (task_dir / "task.toml").write_text("\n".join(toml) + "\n", encoding="utf-8")
    (task_dir / "instructions" / "p1.md").write_text("Coordinate through the world service.\n", encoding="utf-8")
    (task_dir / "environment" / "Dockerfile").write_text("FROM python:3.13-slim\nCOPY world/ /world/\n", encoding="utf-8")
    (task_dir / "environment" / "seat" / "Dockerfile").write_text("FROM python:3.13-slim\n", encoding="utf-8")
    (task_dir / "tests" / "Dockerfile").write_text("FROM python:3.13-slim\nCOPY . /tests/\n", encoding="utf-8")
    for sub in ("environment", "environment/seat", "tests"):
        (task_dir / sub / ".dockerignore").write_text(_DI, encoding="utf-8")
    (task_dir / "environment" / "world" / "world.py").write_text("def health():\n    return {'ok': True}\n", encoding="utf-8")
    (task_dir / "tests" / "verify.py").write_text("def verify():\n    return True\n", encoding="utf-8")
    (task_dir / "solution" / "solve.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    compose = [
        "services:",
        "  main:",
        '    command: ["python3", "/world/world.py"]',
        "    environment:",
        '      SEAT_TOKENS: "{\\"token-p1\\": \\"p1\\"}"',
        "    networks: [p1-world]",
        "    healthcheck:",
        '      test: ["CMD", "curl", "-fsS", "http://localhost:8080/health"]',
        "  p1:",
        "    build: ./seat",
        "    networks: [p1-world]",
        "    environment:",
        '      SEAT_TOKEN: "token-p1"',
        "networks:",
        "  p1-world:",
        "    internal: true",
    ]
    (task_dir / "environment" / "docker-compose.yaml").write_text("\n".join(compose) + "\n", encoding="utf-8")


def _replace(task_dir: Path, rel: str, old: str, new: str) -> None:
    path = task_dir / rel
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def _inject_fault(task_dir: Path, rule: str, variant: int) -> None:
    if rule == "strict-verifier-not-separate":
        _replace(task_dir, "task.toml", 'environment_mode = "separate"', 'environment_mode = "shared"')
    elif rule == "strict-compose-hardening":
        _replace(task_dir, "environment/docker-compose.yaml", "  p1:\n", "  p1:\n    cap_add: [NET_ADMIN]\n")
    elif rule == "strict-dockerfile-leak":
        leak = "COPY tests/ /tests/\n" if variant == 0 else "ADD https://example.invalid/payload /tmp/payload\n"
        with (task_dir / "environment" / "Dockerfile").open("a", encoding="utf-8") as handle:
            handle.write(leak)
    elif rule == "strict-agent-network-open":
        _replace(task_dir, "task.toml", "[agent]\ntimeout_sec = 600.0\nnetwork_mode = \"no-network\"", "[agent]\ntimeout_sec = 600.0\nnetwork_mode = \"public\"")
    elif rule == "strict-compose-network-leak":
        _replace(task_dir, "environment/docker-compose.yaml", "  p1:\n", "  p1:\n    ports: [\"8080:8080\"]\n")
    elif rule == "strict-worktree-escape":
        with (task_dir / "environment" / "Dockerfile").open("a", encoding="utf-8") as handle:
            handle.write("COPY ../outside /tmp/outside\n")
    elif rule == "strict-dockerignore-hygiene":
        _replace(task_dir, "environment/.dockerignore", "**/.git\n", "")
    elif rule == "strict-secret-leak":
        (task_dir / "environment" / "credential.pem").write_text("synthetic non-credential fixture\n", encoding="utf-8")
    elif rule == "strict-git-hook-guard":
        (task_dir / "tests" / "unsafe_git.py").write_text("import subprocess\nsubprocess.run([\"git\", \"status\"], check=True)\n", encoding="utf-8")
    elif rule == "strict-silent-push-open":
        _replace(task_dir, "task.toml", 'comms_mode = "channel"\nallow_push = false', 'comms_mode = "silent"\nallow_push = true')
    elif rule == "strict-process-guard":
        _replace(task_dir, "task.toml", "timeout_sec = 600.0", "timeout_sec = 86401.0")
    elif rule == "strict-missing-timeout":
        replacement = "" if variant == 0 else 'timeout_sec = "invalid"'
        _replace(task_dir, "task.toml", "timeout_sec = 600.0\n", replacement + ("\n" if replacement else ""))
    elif rule == "strict-main-seat-forbidden":
        with (task_dir / "task.toml").open("a", encoding="utf-8") as handle:
            handle.write('\n[agents.main]\ntimeout_sec = 600.0\ninstruction_path = "instructions/p1.md"\n')
    elif rule == "strict-missing-seat-instruction":
        (task_dir / "instructions" / "p1.md").unlink()
    elif rule == "strict-unpinned-base-image":
        image = "python:latest" if variant == 0 else "python"
        _replace(task_dir, "environment/Dockerfile", "python:3.13-slim", image)
    elif rule == "strict-coord-guard":
        _replace(task_dir, "environment/docker-compose.yaml", 'SEAT_TOKEN: "token-p1"', 'SEAT_TOKEN: "token-other"')
    else:
        raise AssertionError(rule)


def _require_strict_codes(run: SimRun, task_dir: Path, case: str, expected: set[str]) -> None:
    report, returncode = run_preflight([str(task_dir)], policy="strict-isolation")
    codes = {str(item["code"]) for item in report["findings"]}
    passed = returncode == 0 and report["passed"]
    run.require(_STEP, case, codes == expected and passed == (not expected), str(sorted(codes)))


def _check_allowed_cases(run: SimRun, root: Path) -> None:
    custom = root / "allowed-instruction-path"
    _write_hardened_task(custom)
    _replace(custom, "task.toml", "[agents.p1]\n", '[agents.p1]\ninstruction_path = "instructions/custom.md"\n')
    (custom / "instructions" / "p1.md").rename(custom / "instructions" / "custom.md")
    _require_strict_codes(run, custom, "valid-instruction-path", set())

    images = root / "allowed-base-images"
    _write_hardened_task(images)
    digest = "sha256:" + "a" * 64
    dockerfile = f"FROM --platform=linux/amd64 python:3.13-slim AS base\nFROM base AS derived\nFROM scratch\nFROM python@{digest}\nFROM derived\nCOPY world/ /world/\n"
    (images / "environment" / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    _require_strict_codes(run, images, "pinned-and-stage-base-images", set())

    sticky = root / "allowed-logs-sticky"
    _write_hardened_task(sticky)
    with (sticky / "environment" / "Dockerfile").open("a", encoding="utf-8") as handle:
        handle.write("RUN chmod 1777 /logs/world\nRUN chmod +t /logs\n")
    _require_strict_codes(run, sticky, "allowed-logs-sticky-bit", set())

    single = root / "allowed-single-agent"
    _write_hardened_task(single)
    _replace(single, "task.toml", "[agents.p1]\ntimeout_sec = 600.0\n", "")
    _require_strict_codes(run, single, "single-agent-needs-no-seat-instruction", set())


def _check_chmod_rejections(run: SimRun, root: Path) -> None:
    commands = ("chmod 777 /logs", "chmod 4777 /logs", "chmod g+s /logs", "chmod 1777 /tmp")
    for index, command in enumerate(commands):
        task_dir = root / f"rejected-chmod-{index}"
        _write_hardened_task(task_dir)
        with (task_dir / "environment" / "Dockerfile").open("a", encoding="utf-8") as handle:
            handle.write(f"RUN {command}\n")
        _require_strict_codes(run, task_dir, f"rejected-chmod-{index}", {"strict-dockerfile-leak"})


def _write_script(task_dir: Path, rel: str, text: str) -> None:
    path = task_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _check_git_adversaries(run: SimRun, root: Path) -> None:
    unsafe = (
        ("bare-diff", "tests/bare_diff.sh", "git diff --quiet\n"),
        ("bare-log", "tests/bare_log.sh", "git log -1\n"),
        ("environment-prefix", "environment/verifier/check.sh", "env -i PATH=/usr/bin:/bin git diff --quiet\n"),
        ("wrong-hook-path", "tests/wrong_hook.sh", "git -c core.hooksPath=/tmp/hooks diff --quiet\n"),
        ("mixed-guard", "tests/mixed_guard.sh", "git -c core.hooksPath=/dev/null diff --quiet\ngit diff --cached --quiet\n"),
    )
    for name, rel, text in unsafe:
        task_dir = root / f"git-{name}"
        _write_hardened_task(task_dir)
        _write_script(task_dir, rel, text)
        _require_strict_codes(run, task_dir, f"adversarial-git-{name}", {"strict-git-hook-guard"})
    safe = (
        ("shell", "tests/safe_git.sh", "git -c core.hooksPath=/dev/null diff --quiet\ngit -c core.hooksPath=/dev/null log -1\n"),
        ("subprocess", "environment/verifier/safe_git.py", "import subprocess\nsubprocess.run([\"git\", \"-c\", \"core.hooksPath=/dev/null\", \"diff\", \"--quiet\"], check=True)\n"),
    )
    for name, rel, text in safe:
        task_dir = root / f"git-safe-{name}"
        _write_hardened_task(task_dir)
        _write_script(task_dir, rel, text)
        _require_strict_codes(run, task_dir, f"adversarial-git-safe-{name}", set())


def _check_compose_adversaries(run: SimRun, root: Path) -> None:
    cases = (
        ("privileged", "    privileged: true\n", {"compose-privileged-forbidden", "strict-compose-hardening"}),
        ("host-network", "    network_mode: host\n", {"compose-host-network-forbidden", "strict-compose-network-leak"}),
        ("host-pid", "    pid: host\n", {"strict-compose-hardening"}),
        ("host-ipc", "    ipc: host\n", {"strict-compose-hardening"}),
        ("host-bind-block", "    volumes:\n      - /tmp/worldwatch-host:/tmp/host\n", {"forbidden-host-mount", "strict-worktree-escape"}),
        ("host-bind-inline", "    volumes: [\"/tmp/worldwatch-host:/tmp/host\"]\n", {"forbidden-host-mount"}),
    )
    for name, snippet, expected in cases:
        task_dir = root / f"compose-{name}"
        _write_hardened_task(task_dir)
        _replace(task_dir, "environment/docker-compose.yaml", "  p1:\n", f"  p1:\n{snippet}")
        _require_strict_codes(run, task_dir, f"adversarial-compose-{name}", expected)
    safe = root / "compose-safe-private-namespaces"
    _write_hardened_task(safe)
    snippet = "    privileged: false\n    pid: private\n    ipc: private\n"
    _replace(safe, "environment/docker-compose.yaml", "  p1:\n", f"  p1:\n{snippet}")
    _require_strict_codes(run, safe, "adversarial-compose-safe-private-namespaces", set())


def _check_dockerfile_adversaries(run: SimRun, root: Path) -> None:
    cases = (
        ("environment-latest", "environment/Dockerfile", "python:latest"),
        ("tests-bare", "tests/Dockerfile", "python"),
        ("seat-uppercase-latest", "environment/seat/Dockerfile", "python:LATEST"),
        ("registry-port-without-tag", "environment/Dockerfile", "registry.example:5000/team/python"),
    )
    for name, rel, image in cases:
        task_dir = root / f"dockerfile-{name}"
        _write_hardened_task(task_dir)
        text = f"FROM python:3.13-slim AS base\nFROM {image} AS final\nCOPY . /app/\n"
        (task_dir / rel).write_text(text, encoding="utf-8")
        _require_strict_codes(run, task_dir, f"adversarial-dockerfile-{name}", {"strict-unpinned-base-image"})


def _check_hygiene_adversaries(run: SimRun, root: Path) -> None:
    for name, pattern in (("vcs", "**/.git\n"), ("tests", "**/tests\n"), ("solution", "**/solution\n")):
        task_dir = root / f"dockerignore-missing-{name}"
        _write_hardened_task(task_dir)
        _replace(task_dir, "environment/.dockerignore", pattern, "")
        _require_strict_codes(run, task_dir, f"adversarial-dockerignore-missing-{name}", {"strict-dockerignore-hygiene"})
    minimal = root / "dockerignore-minimal-clean"
    _write_hardened_task(minimal)
    minimal_di = "**/__pycache__\n*.py[cod]\n**/.git\n.env*\n*.pem\n*.key\ntests\nsolution\nhidden\n"
    for sub in ("environment", "environment/seat", "tests"):
        (minimal / sub / ".dockerignore").write_text(minimal_di, encoding="utf-8")
    _write_script(minimal, "environment/.env.example", "API_KEY=placeholder\n")
    _write_script(minimal, "environment/.env.template", "API_KEY=placeholder\n")
    _require_strict_codes(run, minimal, "adversarial-dockerignore-minimal-clean", set())
    secrets = (
        ("dotenv", "environment/.env", "API_KEY=placeholder\n"),
        ("dotenv-variant", "environment/.env.production", "API_KEY=placeholder\n"),
        ("pem", "environment/identity.pem", "synthetic non-credential fixture\n"),
        ("key", "tests/identity.key", "synthetic non-credential fixture\n"),
        ("token", "tests/token.txt", "token = \"" + "sk-" + "A" * 20 + "\"\n"),
    )
    for name, rel, text in secrets:
        task_dir = root / f"secret-{name}"
        _write_hardened_task(task_dir)
        _write_script(task_dir, rel, text)
        _require_strict_codes(run, task_dir, f"adversarial-secret-{name}", {"strict-secret-leak"})
    for name, rel in (("environment", "environment/escape"), ("tests", "tests/escape")):
        task_dir = root / f"symlink-{name}"
        _write_hardened_task(task_dir)
        outside = root / f"outside-{name}.txt"
        outside.write_text("synthetic external fixture\n", encoding="utf-8")
        (task_dir / rel).symlink_to(outside)
        _require_strict_codes(run, task_dir, f"adversarial-escaping-symlink-{name}", {"symlink-forbidden"})


def _check_order_determinism(run: SimRun, root: Path) -> None:
    order = root / "order"
    z_task = order / "z-task"
    a_task = order / "a-task"
    _write_hardened_task(z_task)
    _write_hardened_task(a_task)
    forward_targets = [str(a_task), str(z_task)]
    reverse_targets = [str(z_task), str(a_task)]
    forward, forward_rc = run_preflight(forward_targets, policy="strict-isolation")
    reverse, reverse_rc = run_preflight(reverse_targets, policy="strict-isolation")
    forward_normalized = {key: value for key, value in forward.items() if key != "targets"}
    reverse_normalized = {key: value for key, value in reverse.items() if key != "targets"}
    run.require(_STEP, "multi-task-input-order-returncodes", forward_rc == 0 and reverse_rc == 0, str((forward_rc, reverse_rc)))
    run.require(_STEP, "multi-task-input-order-target-echo", forward["targets"] == forward_targets and reverse["targets"] == reverse_targets)
    run.require(_STEP, "multi-task-input-order-canonical", canonical_json(forward_normalized) == canonical_json(reverse_normalized), "canonical reports differ")
    run.require(_STEP, "multi-task-input-order-render", render_preflight(forward).encode() == render_preflight(reverse).encode(), "rendering differs")
    discovery_target = [str(order)]
    baseline, baseline_rc = run_preflight(discovery_target, policy="strict-isolation")
    real_scandir = os.scandir
    real_iterdir = Path.iterdir

    def reverse_scandir(path: Path) -> list[os.DirEntry[str]]:
        return sorted(real_scandir(path), key=lambda entry: entry.name, reverse=True)

    def reverse_iterdir(path: Path) -> Iterator[Path]:
        return iter(sorted(real_iterdir(path), key=lambda entry: entry.name, reverse=True))

    with patch("os.scandir", new=reverse_scandir), patch.object(Path, "iterdir", new=reverse_iterdir):
        reversed_report, reversed_rc = run_preflight(discovery_target, policy="strict-isolation")
    run.require(_STEP, "reversed-enumeration-returncodes", baseline_rc == 0 and reversed_rc == 0, str((baseline_rc, reversed_rc)))
    run.require(_STEP, "reversed-enumeration-canonical", canonical_json(baseline).encode() == canonical_json(reversed_report).encode(), "canonical reports differ")
    run.require(_STEP, "reversed-enumeration-render", render_preflight(baseline).encode() == render_preflight(reversed_report).encode(), "rendering differs")


def exercise_s11_preflight_strict(run: SimRun, root: Path, rng: Random) -> None:
    run.scenarios += 1
    clean = root / "clean"
    _write_hardened_task(clean)
    standard, standard_rc = run_preflight([str(clean)])
    strict, strict_rc = run_preflight([str(clean)], policy="strict-isolation")
    run.require(_STEP, "hardened-task-passes-standard", standard_rc == 0 and standard["passed"] and standard["policy"] == "standard", str(standard["findings"]))
    run.require(_STEP, "hardened-task-passes-strict", strict_rc == 0 and strict["passed"] and strict["policy"] == "strict-isolation", str(strict["findings"]))
    run.require(_STEP, "standard-render-unchanged", "policy:" not in render_preflight(standard))
    run.require(_STEP, "strict-render-names-policy", "policy: strict-isolation" in render_preflight(strict))
    rejected = False
    try:
        run_preflight([str(clean)], policy="unknown")
    except InputError:
        rejected = True
    run.require(_STEP, "unknown-policy-rejected", rejected)
    _check_allowed_cases(run, root)
    _check_chmod_rejections(run, root)
    if run.seed == 0:
        _check_git_adversaries(run, root)
        _check_compose_adversaries(run, root)
        _check_dockerfile_adversaries(run, root)
        _check_hygiene_adversaries(run, root)
        _check_order_determinism(run, root)
    variant = rng.randrange(2)
    for rule in _RULES:
        faulty = root / rule
        _write_hardened_task(faulty)
        _inject_fault(faulty, rule, variant)
        report, returncode = run_preflight([str(faulty)], policy="strict-isolation")
        codes = {str(item["code"]) for item in report["findings"]}
        strict_codes = {code for code in codes if code.startswith("strict-")}
        run.require(_STEP, f"fault-{rule}", returncode == 1 and strict_codes == {rule} and codes == {rule}, str(sorted(codes)))
    run.record("preflight-strict", {"rules": sorted(_RULES), "variant": variant})
