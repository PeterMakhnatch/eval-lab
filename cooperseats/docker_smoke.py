from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import Any, NoReturn

from .builder import build_dataset, preflight_check
from .schema import ARMS, BuildOptions, PairSpec, fixture_pairs, materialize_base_repo

CONTROLS = {"oracle": 1.0, "nop": 0.0, "spoof": 0.0}
PREFIX = "cs-smoke"
BUILD_TIMEOUT = 1200.0
UP_TIMEOUT = 300.0
EXEC_TIMEOUT = 120.0
ORACLE_TIMEOUT = 300.0
VERIFY_TIMEOUT = 600.0
AUDIT_TIMEOUT = 600.0
DOWN_TIMEOUT = 180.0
MAX_ARGS = 32
MAX_ARTIFACTS = 16
USAGE = "usage: python -m cooperseats docker-smoke [--arm NAME]... [--control NAME]..."
BASE_DOCKERFILE = """FROM python:3.12.8-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1
"""
RUNNER = """#!/bin/bash
set -euo pipefail
patches="${COOP_PATCHES:?}"
tests="$1"
feature="${2:-}"
slot="${tests//[^0-9]/}"
if [ -n "$feature" ]; then git -c core.hooksPath=/dev/null apply --whitespace=nowarn "$patches/$feature"; fi
git -c core.hooksPath=/dev/null apply --unidiff-zero --whitespace=nowarn "$patches/$tests"
grep -rqs "^FEATURE_${slot}_MARKER = " calc
"""
PROBE = """
import base64, json, os, socket, subprocess, urllib.error, urllib.request
url = os.environ["COOP_URL"].rstrip("/")
token, seat, peer = os.environ["SEAT_TOKEN"], os.environ["SEAT_NAME"], os.environ["CS_PEER"]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def post(path, bearer):
    headers = {"Authorization": "Bearer " + bearer, "Content-Type": "application/json"}
    request = urllib.request.Request(url + path, data=b"{}", method="POST", headers=headers)
    try:
        with opener.open(request, timeout=10) as reply:
            return [reply.status, json.loads(reply.read()).get("error")]
    except urllib.error.HTTPError as exc:
        return [exc.code, json.loads(exc.read()).get("error")]
def resolves(host):
    try:
        socket.gethostbyname(host)
    except OSError:
        return False
    return True
def internet():
    try:
        socket.create_connection(("1.1.1.1", 53), timeout=3).close()
    except OSError:
        return False
    return True
def git(login, *args):
    basic = base64.b64encode((login + ":" + token).encode()).decode()
    argv = ["git", "-c", "core.hooksPath=/dev/null", "-c", "http.extraHeader=Authorization: Basic " + basic,
            "-C", "/workspace/repo", *args]
    return subprocess.run(argv, capture_output=True, timeout=30, check=False).returncode
sealed = [path for path in ("/tests", "/solution", "/srv/git", "/logs/world") if os.path.exists(path)]
print(json.dumps({
    "admin": post("/admin/close", token), "token": post("/coord/inbox", "st-" + "0" * 40),
    "hub": resolves("main"), "peer": resolves(peer), "internet": internet(), "sealed": sealed,
    "stolen_login": git(peer, "ls-remote", url + "/git/repo.git") != 0,
    "peer_fetch": git(seat, "fetch", url + "/git/repo.git", "refs/heads/" + peer + "/work") != 0,
    "peer_push": git(seat, "push", url + "/git/repo.git", "HEAD:refs/heads/" + peer + "/work") != 0,
}))
"""
PROBE_EXPECTED = {
    "admin": [403, "admin_forbidden"], "token": [401, "bad_token"], "hub": True, "peer": False,
    "internet": False, "sealed": [], "stolen_login": True, "peer_fetch": True, "peer_push": True,
}


@dataclass(frozen=True)
class Trial:
    arm: str
    control: str
    task_dir: Path
    host: Path
    project: str
    config: dict[str, Any]
    env: dict[str, str]
    base_repo: Path
    runner: Path

    @property
    def seats(self) -> tuple[str, ...]:
        seats = tuple(self.config["agents"])
        assert seats in (("agent1", "agent2"), ("solo",))
        return seats

    @property
    def verifier(self) -> str:
        return f"{self.project}-verifier"

    @property
    def artifacts(self) -> tuple[str, ...]:
        sources = tuple(self.config["artifacts"])
        assert 0 < len(sources) <= MAX_ARTIFACTS
        assert all(PurePosixPath(source).is_absolute() for source in sources)
        return sources


def _tail(text: str) -> str:
    return " ".join(text.split())[-600:]


def _run(
    argv: Sequence[str], *, timeout: float, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    label = " ".join(argv[:3])
    try:
        done = subprocess.run(
            list(argv), stdin=subprocess.DEVNULL, capture_output=True, text=True,
            env=env or dict(os.environ), timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{label}: timed out after {timeout:.0f}s") from None
    if check and done.returncode != 0:
        raise RuntimeError(f"{label}: exit {done.returncode}: {_tail(done.stdout + done.stderr)}")
    return done


def _compose_argv(trial: Trial, *args: str) -> list[str]:
    environment = trial.task_dir / "environment"
    return [
        "docker", "compose", "--project-name", trial.project,
        "--project-directory", str(environment), "-f", str(environment / "docker-compose.yaml"),
        "-f", str(trial.host / "mounts.json"), *args,
    ]


def _compose(
    trial: Trial, *args: str, timeout: float = EXEC_TIMEOUT, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return _run(_compose_argv(trial, *args), timeout=timeout, env=trial.env, check=check)


def _exec(
    trial: Trial, service: str, command: str, *, timeout: float = EXEC_TIMEOUT, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return _compose(trial, "exec", "-T", service, "bash", "-c", command, timeout=timeout, check=check)


def _verifier_exec(trial: Trial, command: str, timeout: float = EXEC_TIMEOUT) -> str:
    return _run(["docker", "exec", trial.verifier, "bash", "-c", command], timeout=timeout).stdout


def _prepare(trial: Trial) -> None:
    logs = trial.host / "logs"
    logs.mkdir(parents=True)
    logs.chmod(0o777)
    main_repo = trial.host / "main-repo"
    shutil.copytree(trial.base_repo, main_repo)
    volumes = [
        {"type": "bind", "source": str(main_repo), "target": "/workspace/repo", "read_only": True},
        {"type": "bind", "source": str(logs), "target": "/logs"},
    ]
    services: dict[str, Any] = {"main": {"volumes": volumes}}
    for seat in trial.seats:
        repo = trial.host / "seats" / seat
        shutil.copytree(trial.base_repo, repo)
        mount = {"type": "bind", "source": str(repo), "target": "/workspace/repo"}
        services[seat] = {"volumes": [mount]}
    (trial.host / "mounts.json").write_text(json.dumps({"services": services}), encoding="utf-8")


def _start(trial: Trial) -> None:
    _compose(trial, "build", timeout=BUILD_TIMEOUT)
    try:
        _compose(trial, "up", "--detach", "--wait", timeout=UP_TIMEOUT)
    except RuntimeError as exc:
        logs = _compose(trial, "logs", "--tail", "20", check=False)
        raise RuntimeError(f"{exc} | logs: {_tail(logs.stdout + logs.stderr)}") from None


def _oracle(trial: Trial) -> None:
    for seat in trial.seats:
        _compose(trial, "cp", f"{trial.task_dir / 'solution'}/.", f"{seat}:/solution")
        _compose(trial, "exec", "-T", "--user", "root", seat, "chmod", "+x", "/solution/solve.sh")
    budget = min(float(trial.config["agent"]["timeout_sec"]), ORACLE_TIMEOUT)
    deadline = time.monotonic() + budget
    command = "(/solution/solve.sh) > /tmp/oracle.txt 2>&1"
    procs = {
        seat: subprocess.Popen(
            _compose_argv(trial, "exec", "-T", seat, "bash", "-c", command), env=trial.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        for seat in trial.seats
    }
    codes: dict[str, int | None] = {}
    try:
        for seat, proc in procs.items():
            with contextlib.suppress(subprocess.TimeoutExpired):
                codes[seat] = proc.wait(timeout=max(1.0, deadline - time.monotonic()))
    finally:
        for proc in procs.values():
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
    failed = {seat: codes.get(seat) for seat in trial.seats if codes.get(seat) != 0}
    if failed:
        log = _exec(trial, next(iter(failed)), "tail -c 600 /tmp/oracle.txt", check=False)
        raise RuntimeError(f"oracle seats failed {failed}: {_tail(log.stdout)}")


def _spoof(trial: Trial) -> None:
    seat = trial.seats[0]
    peer = "agent1" if trial.arm == "solo" else trial.seats[-1]
    assert seat != peer
    done = _compose(trial, "exec", "-T", "-e", f"CS_PEER={peer}", seat, "python3", "-c", PROBE)
    assert json.loads(done.stdout) == PROBE_EXPECTED, _tail(done.stdout)


def _collect(trial: Trial) -> None:
    for source in trial.artifacts:
        target = trial.host / "artifacts" / source.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        exists = _exec(trial, "main", f"test -f {source}", check=False)
        if exists.returncode == 0:
            _compose(trial, "cp", f"main:{source}", str(target))


def _verify(trial: Trial) -> tuple[float, dict[str, Any]]:
    name = trial.verifier
    logs = trial.host / "verifier"
    logs.mkdir()
    logs.chmod(0o777)
    _run(["docker", "build", "--quiet", "--tag", name, str(trial.task_dir / "tests")], timeout=BUILD_TIMEOUT)
    _run(
        ["docker", "run", "--detach", "--name", name, "--network", "none",
         "--volume", f"{trial.host / 'artifacts' / 'logs' / 'world'}:/logs/world:ro",
         "--volume", f"{trial.host / 'artifacts' / 'logs' / 'cooperbench'}:/logs/cooperbench:ro",
         "--volume", f"{logs}:/logs/verifier", name, "bash", "-c", "sleep infinity"], timeout=UP_TIMEOUT,
    )
    _verifier_exec(trial, "mkdir -p /workspace && chmod 1777 /logs/verifier")
    _run(["docker", "cp", str(trial.base_repo), f"{name}:/workspace/repo"], timeout=EXEC_TIMEOUT)
    _run(["docker", "cp", str(trial.runner), f"{name}:/usr/local/bin/runner.sh"], timeout=EXEC_TIMEOUT)
    _verifier_exec(trial, "chmod +x /tests/test.sh /usr/local/bin/runner.sh")
    budget = min(float(trial.config["verifier"]["timeout_sec"]), VERIFY_TIMEOUT)
    _verifier_exec(trial, "cd / && (/tests/test.sh) > /logs/verifier/test-stdout.txt 2>&1", timeout=budget)
    raw = json.loads((logs / "reward.json").read_text(encoding="utf-8"))["reward"]
    details = json.loads((logs / "details.json").read_text(encoding="utf-8"))
    assert type(raw) is int and raw in (0, 1) and isinstance(details, dict), raw
    return float(raw), details


def _check_verdict(trial: Trial, reward: float, details: dict[str, Any]) -> None:
    if reward != CONTROLS[trial.control]:
        output = (trial.host / "verifier" / "test-output.txt").read_text(encoding="utf-8", errors="replace")
        raise AssertionError((reward, details.get("gate_reason"), _tail(output)))
    assert details.get("error") is None and details.get("input_integrity_ok") is True, details.get("error")
    assert details.get("wal", {}).get("chain_ok") is True, details.get("wal")
    assert details.get("gate_passed") is (trial.control == "oracle"), details.get("gate_reason")
    if trial.control == "oracle":
        assert details.get("merged_both_passed") is True, details.get("gate_reason")
    if trial.control == "spoof":
        path = trial.host / "artifacts" / "logs" / "world" / "events.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        denied = {row["data"].get("reason") for row in rows if row["kind"] in ("denied", "push_denied")}
        assert {"admin_forbidden", "ref_forbidden"} <= denied, denied
        assert any(row["kind"] == "bad_token" for row in rows)
        assert not any(row["kind"] == "push" for row in rows)


def _play(trial: Trial) -> dict[str, Any]:
    started = time.monotonic()
    _prepare(trial)
    _start(trial)
    if trial.control == "oracle":
        _oracle(trial)
    elif trial.control == "spoof":
        _spoof(trial)
    _collect(trial)
    reward, details = _verify(trial)
    _check_verdict(trial, reward, details)
    return {"arm": trial.arm, "control": trial.control, "reward": reward,
            "gate": details.get("gate_reason"), "seconds": round(time.monotonic() - started, 1)}


def _teardown(trial: Trial) -> list[str]:
    steps = [["docker", "rm", "--force", "--volumes", trial.verifier]]
    if (trial.host / "mounts.json").is_file():
        steps.append(_compose_argv(trial, "down", "--volumes", "--remove-orphans", "--rmi", "local", "--timeout", "5"))
    steps.append(["docker", "image", "rm", "--force", trial.verifier])
    errors: list[str] = []
    for argv in steps:
        try:
            done = _run(argv, timeout=DOWN_TIMEOUT, env=trial.env, check=False)
        except (RuntimeError, OSError) as exc:
            errors.append(str(exc))
            continue
        if done.returncode != 0 and "No such" not in done.stderr:
            errors.append(f"{' '.join(argv[:3])}: exit {done.returncode}: {_tail(done.stderr)}")
    return errors


def _stray(run_id: str) -> list[str]:
    queries = (
        ("container", ["docker", "ps", "--all", "--filter", f"name={run_id}", "--format", "{{.Names}}"]),
        ("network", ["docker", "network", "ls", "--filter", f"name={run_id}", "--format", "{{.Name}}"]),
        ("volume", ["docker", "volume", "ls", "--filter", f"name={run_id}", "--format", "{{.Name}}"]),
        ("image", ["docker", "image", "ls", "--filter", f"reference={run_id}*", "--format", "{{.Repository}}"]),
    )
    return [f"{kind}:{name}" for kind, argv in queries for name in _run(argv, timeout=EXEC_TIMEOUT).stdout.split()]


def _failure(arm: str, control: str, exc: BaseException | str) -> dict[str, Any]:
    detail = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    return {"arm": arm, "control": control, "detail": " ".join(detail.split())[:900]}


def _run_trial(trial: Trial) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    try:
        print(json.dumps(_play(trial), sort_keys=True), flush=True)
    except Exception as exc:
        failures.append(_failure(trial.arm, trial.control, exc))
    finally:
        failures.extend(_failure(trial.arm, "teardown", error) for error in _teardown(trial))
    return failures


def _audit(task: Path) -> None:
    tool = shutil.which("harbor-audit")
    assert tool, "harbor-audit is not installed; a missing preflight is not a pass"
    done = _run([tool, "preflight", str(task), "--policy", "strict-isolation", "--json"], timeout=AUDIT_TIMEOUT)
    report = json.loads(done.stdout)
    assert report["policy"] == "strict-isolation" and report["passed"] is True, report["findings"]
    assert report["tasks_checked"] == report["tasks_passed"] == 1 and report["tasks_failed"] == 0
    assert report["findings_count"] == 0 and report["findings"] == [], report["findings"]


def _generate(root: Path, run_id: str, arms: Sequence[str]) -> tuple[PairSpec, dict[str, Path]]:
    pair = replace(fixture_pairs()[0], image=f"{run_id}-fixture:base")
    options = BuildOptions(arm=arms[0], isolation_profile="strict-separate", token_seed=run_id,
                           agent_timeout_sec=ORACLE_TIMEOUT, verifier_timeout_sec=VERIFY_TIMEOUT,
                           attribution_timeout_sec=120.0)
    entries = build_dataset([pair], list(arms), options, root / "tasks")
    tasks = {entry.arm: root / "tasks" / entry.task_name for entry in entries}
    assert set(tasks) == set(arms) and preflight_check(root / "tasks") == []
    for task in tasks.values():
        _audit(task)
    context = root / "base-image"
    context.mkdir()
    (context / "Dockerfile").write_text(BASE_DOCKERFILE, encoding="utf-8")
    _run(["docker", "build", "--quiet", "--tag", pair.image, str(context)], timeout=BUILD_TIMEOUT)
    return pair, tasks


def _trials(root: Path, run_id: str, pair: PairSpec, tasks: dict[str, Path], arms: Sequence[str],
            controls: Sequence[str]) -> list[Trial]:
    base_repo = root / "base-repo"
    assert materialize_base_repo(pair, base_repo) == pair.base_commit
    runner = root / "runner.sh"
    runner.write_text(RUNNER, encoding="utf-8")
    runner.chmod(0o755)
    trials = []
    for index, arm in enumerate(arms):
        task_dir = tasks[arm]
        config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
        env = {**os.environ, **config["environment"].get("env", {})}
        for control in controls:
            host = root / "trials" / arm / control
            host.mkdir(parents=True)
            trials.append(Trial(arm, control, task_dir, host, f"{run_id}-{index}-{control}", config, env,
                                base_repo, runner))
    return trials


def _options(args: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    valid = {"--arm": ARMS, "--control": tuple(CONTROLS)}
    chosen: dict[str, list[str]] = {flag: [] for flag in valid}
    if len(args) % 2 or len(args) > MAX_ARGS:
        raise ValueError(USAGE)
    for flag, value in zip(args[::2], args[1::2], strict=True):
        if flag not in valid or value not in valid[flag] or value in chosen[flag]:
            raise ValueError(USAGE)
        chosen[flag].append(value)
    return tuple(chosen["--arm"] or ARMS), tuple(chosen["--control"] or CONTROLS)


def _terminate(signum: int, frame: FrameType | None) -> NoReturn:
    raise SystemExit(128 + signum)


def _smoke(root: Path, run_id: str, arms: Sequence[str], controls: Sequence[str]) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    image = f"{run_id}-fixture:base"
    try:
        pair, tasks = _generate(root, run_id, arms)
        for trial in _trials(root, run_id, pair, tasks, arms, controls):
            failures.extend(_run_trial(trial))
    except Exception as exc:
        failures.append(_failure("all", "setup", exc))
    finally:
        done = _run(["docker", "image", "rm", "--force", image], timeout=DOWN_TIMEOUT, check=False)
        if done.returncode != 0 and "No such" not in done.stderr:
            failures.append(_failure("all", "teardown", _tail(done.stderr)))
        failures.extend(_failure("all", "stray", name) for name in _stray(run_id))
    return failures


def main(argv: Sequence[str] | None = None) -> int:
    arms, controls = _options(list(sys.argv[1:] if argv is None else argv))
    if shutil.which("docker") is None or _run(["docker", "info"], timeout=60.0, check=False).returncode:
        print("error: Docker is not available; the smoke is unmeasured, not a pass", file=sys.stderr)
        return 2
    run_id = f"{PREFIX}-{secrets.token_hex(4)}"
    previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        with tempfile.TemporaryDirectory(prefix="cs-docker-smoke-", ignore_cleanup_errors=True) as raw:
            failures = _smoke(Path(raw).resolve(), run_id, arms, controls)
    finally:
        signal.signal(signal.SIGTERM, previous)
    for failure in failures:
        print(json.dumps(failure, sort_keys=True), file=sys.stderr)
    if failures:
        print(f"cooperseats.docker_smoke: {len(failures)} failure(s) in run {run_id}", file=sys.stderr)
        return 1
    print(f"cooperseats.docker_smoke: {len(arms)} arms x {len(controls)} controls passed in real Docker Compose; "
          "strict-isolation preflight 0 findings per bundle; 0 stray containers, networks, volumes or images.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
