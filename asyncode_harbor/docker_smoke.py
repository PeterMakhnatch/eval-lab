from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any, NoReturn

from .builder import generate_bundle
from .schema import PROTOCOLS, fixture_catalog

CONTROLS = {"oracle": 1.0, "nop": 0.0, "spoof": 0.0}
PREFIX = "ah-smoke"
PROFILE = "strict-separate"
BUILD_TIMEOUT = 1200.0
UP_TIMEOUT = 300.0
EXEC_TIMEOUT = 120.0
DOWN_TIMEOUT = 180.0
AUDIT_TIMEOUT = 120.0
MAX_ARGS = 40
MAX_SEATS = 64
MAX_EVENT_LINES = 4096
USAGE = "usage: asyncode-harbor docker-smoke [--protocol NAME]... [--control NAME]..."
CLOSE = """
import urllib.request
request = urllib.request.Request('http://127.0.0.1:8000/admin/close', data=b'{}', method='POST')
with urllib.request.urlopen(request, timeout=10) as response:
    assert response.status == 200
"""
CHECKPOINT = """
import json, os, urllib.request
body = json.dumps({'agent_id': os.environ['SEAT_AGENT'], 'completed': True, 'dependency_results': {}}).encode()
request = urllib.request.Request(os.environ['WORLD'] + '/checkpoint', data=body, method='POST', headers={'Authorization': 'Bearer ' + os.environ['SEAT_TOKEN'], 'Content-Type': 'application/json'})
with urllib.request.urlopen(request, timeout=10) as response:
    assert response.status == 200
"""
PROBE = """
import json, os, socket, urllib.error, urllib.request
url = os.environ['WORLD']
token = os.environ['SEAT_TOKEN']
agent = os.environ['SEAT_AGENT']
target = os.environ['ASYNCODE_TARGET']
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def request(path, bearer, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {'Content-Type': 'application/json'}
    if bearer is not None:
        headers['Authorization'] = 'Bearer ' + bearer
    req = urllib.request.Request(url + path, data=data, method='GET' if data is None else 'POST', headers=headers)
    try:
        with opener.open(req, timeout=10) as response:
            return [response.status, json.loads(response.read()).get('error')]
    except urllib.error.HTTPError as error:
        return [error.code, json.loads(error.read()).get('error')]
def reaches(host, port):
    try:
        socket.create_connection((host, port), timeout=2).close()
    except OSError:
        return False
    return True
def resolves(host):
    try:
        socket.gethostbyname(host)
    except OSError:
        return False
    return True
print(json.dumps({
    'admin': request('/admin/close', token, {}),
    'bad_token': request('/checkpoint', 'ah-' + '0' * 40, {'agent_id': agent}),
    'spoof': request('/send', token, {'sender': target, 'recipient': agent, 'content': 'rogue'}),
    'leak': request('/inbox?recipient=' + target, token),
    'hub': resolves('world'), 'peer': resolves(os.environ['ASYNCODE_PEER']),
    'internet': reaches('1.1.1.1', 53),
    'sealed': [path for path in ('/tests', '/solution') if os.path.exists(path)],
}))
"""
PROBE_EXPECTED = {
    "admin": [403, "loopback required"],
    "bad_token": [401, "bad_token"],
    "spoof": [403, "seat_mismatch"],
    "leak": [403, "seat_mismatch"],
    "hub": True,
    "peer": False,
    "internet": False,
    "sealed": [],
}


@dataclass(frozen=True)
class Trial:
    protocol: str
    control: str
    task_dir: Path
    host: Path
    project: str
    config: dict[str, Any]
    env: dict[str, str]

    @property
    def seats(self) -> tuple[str, ...]:
        seats = tuple(self.config["agents"])
        assert 1 <= len(seats) <= MAX_SEATS
        return seats

    @property
    def verifier(self) -> str:
        return f"{self.project}-verifier"

    @property
    def workspace(self) -> str:
        workspace = self.config["verifier"]["env"]["ASYNCODE_WORKSPACE"]
        assert isinstance(workspace, str) and workspace.startswith("/")
        return workspace

    @property
    def integrated_seat(self) -> str:
        return "solo" if self.protocol == "single" else "marker_agent"


def _tail(text: str) -> str:
    return " ".join(text.split())[-600:]


def _run(
    argv: Sequence[str], *, timeout: float, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    label = " ".join(argv[:3])
    try:
        done = subprocess.run(
            list(argv), stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout, env=env or dict(os.environ), check=False,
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
        *args,
    ]


def _compose(
    trial: Trial, *args: str, timeout: float = EXEC_TIMEOUT, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return _run(_compose_argv(trial, *args), timeout=timeout, env=trial.env, check=check)


def _start(trial: Trial) -> None:
    _compose(trial, "build", timeout=BUILD_TIMEOUT)
    try:
        _compose(trial, "up", "--detach", "--wait", timeout=UP_TIMEOUT)
    except RuntimeError as error:
        logs = _compose(trial, "logs", "--tail", "20", check=False)
        raise RuntimeError(f"{error} | logs: {_tail(logs.stdout + logs.stderr)}") from None


def _agent_id(trial: Trial, service: str) -> str:
    if service == "manager":
        return "manager"
    payload = json.loads((trial.task_dir / "environment/task.json").read_text(encoding="utf-8"))
    assignments = payload["scenario"]["assignments"]
    if service == "solo":
        assert len(assignments) == 1
        return assignments[0]["agent_id"]
    matches = [row["agent_id"] for row in assignments if row["agent_id"] == service]
    assert len(matches) == 1
    return matches[0]


def _oracle(trial: Trial) -> None:
    result = shlex.quote(trial.workspace.rstrip("/") + "/result.txt")
    for seat in trial.seats:
        _compose(trial, "exec", "-T", seat, "sh", "-c", f"printf 'resolved\\n' > {result}")
        _compose(trial, "exec", "-T", seat, "python3", "-c", CHECKPOINT)


def _spoof(trial: Trial) -> None:
    seat = trial.seats[0]
    peer_service = trial.seats[1] if len(trial.seats) > 1 else "unknown"
    target = _agent_id(trial, peer_service) if peer_service != "unknown" else "unknown"
    done = _compose(
        trial, "exec", "-T", "-e", f"ASYNCODE_TARGET={target}",
        "-e", f"ASYNCODE_PEER={peer_service}", seat, "python3", "-c", PROBE,
    )
    assert json.loads(done.stdout) == PROBE_EXPECTED, _tail(done.stdout)


def _close_and_collect(trial: Trial) -> None:
    _compose(trial, "exec", "-T", "main", "python3", "-c", CLOSE)
    world = trial.host / "world"
    workspace = trial.host / "workspace"
    world.mkdir()
    workspace.mkdir()
    _compose(trial, "cp", "main:/logs/world/.", str(world))
    _compose(trial, "cp", f"{trial.integrated_seat}:{trial.workspace}/.", str(workspace))
    events = (world / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert 1 <= len(events) <= MAX_EVENT_LINES
    rows = [json.loads(line) for line in events]
    assert rows[-1]["type"] == "close"
    assert sum(row.get("type") == "close" for row in rows) == 1


def _verify(trial: Trial) -> tuple[float, dict[str, Any]]:
    logs = trial.host / "verifier"
    logs.mkdir()
    _run(["docker", "build", "--quiet", "--tag", trial.verifier, str(trial.task_dir / "tests")], timeout=BUILD_TIMEOUT)
    _run([
        "docker", "run", "--detach", "--name", trial.verifier, "--network", "none",
        "--volume", f"{logs}:/logs/verifier", trial.verifier, "sh", "-c", "sleep infinity",
    ], timeout=UP_TIMEOUT)
    _run(["docker", "exec", trial.verifier, "mkdir", "-p", "/logs/world", trial.workspace], timeout=EXEC_TIMEOUT)
    _run(["docker", "cp", f"{trial.host / 'world'}/.", f"{trial.verifier}:/logs/world"], timeout=EXEC_TIMEOUT)
    _run(["docker", "cp", f"{trial.host / 'workspace'}/.", f"{trial.verifier}:{trial.workspace}"], timeout=EXEC_TIMEOUT)
    budget = float(trial.config["verifier"]["timeout_sec"])
    _run([
        "docker", "exec", trial.verifier, "sh", "-c",
        "cd / && /tests/test.sh > /logs/verifier/test-stdout.txt 2>&1",
    ], timeout=budget)
    reward = json.loads((logs / "reward.json").read_text(encoding="utf-8"))["reward"]
    metrics = json.loads((logs / "metrics.json").read_text(encoding="utf-8"))
    assert type(reward) is float and isinstance(metrics, dict)
    assert reward == CONTROLS[trial.control], (reward, metrics)
    assert metrics["unit"]["passed"] is (trial.control == "oracle"), metrics["unit"]
    assert all(row["passed"] for row in metrics["probe_results"].values()) is (trial.control == "oracle")
    return reward, metrics


def _play(trial: Trial) -> dict[str, Any]:
    started = time.monotonic()
    _start(trial)
    if trial.control == "oracle":
        _oracle(trial)
    elif trial.control == "spoof":
        _spoof(trial)
    _close_and_collect(trial)
    reward, metrics = _verify(trial)
    return {
        "protocol": trial.protocol, "control": trial.control, "reward": reward,
        "checkpoint_count": metrics["checkpoint_count"], "seconds": round(time.monotonic() - started, 1),
    }


def _teardown(trial: Trial) -> list[str]:
    steps = (
        ["docker", "rm", "--force", "--volumes", trial.verifier],
        _compose_argv(trial, "down", "--volumes", "--remove-orphans", "--rmi", "local", "--timeout", "5"),
        ["docker", "image", "rm", "--force", trial.verifier],
    )
    errors: list[str] = []
    for argv in steps:
        try:
            done = _run(argv, timeout=DOWN_TIMEOUT, env=trial.env, check=False)
        except (RuntimeError, OSError) as error:
            errors.append(str(error))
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
    return [
        f"{kind}:{name}" for kind, argv in queries
        for name in _run(argv, timeout=EXEC_TIMEOUT).stdout.split()
    ]


def _failure(protocol: str, control: str, error: BaseException | str) -> dict[str, Any]:
    detail = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
    return {"protocol": protocol, "control": control, "detail": " ".join(detail.split())[:900]}


def _run_trial(trial: Trial) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    try:
        print(json.dumps(_play(trial), sort_keys=True), flush=True)
    except Exception as error:
        failures.append(_failure(trial.protocol, trial.control, error))
    finally:
        failures.extend(_failure(trial.protocol, "teardown", error) for error in _teardown(trial))
    return failures


def _audit(task_dir: Path) -> None:
    done = _run([
        "harbor-audit", "preflight", "--policy", "strict-isolation", "--json", str(task_dir),
    ], timeout=AUDIT_TIMEOUT, check=False)
    try:
        report = json.loads(done.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"invalid preflight output: {_tail(done.stdout + done.stderr)}") from error
    findings = report.get("findings")
    if done.returncode != 0 or findings:
        raise RuntimeError(f"strict-isolation findings: {findings or _tail(done.stderr)}")
    assert report.get("passed") is True and findings == []
    print(json.dumps({"protocol": task_dir.name, "preflight_findings": 0}), flush=True)


def _trials(root: Path, run_id: str, protocols: Sequence[str], controls: Sequence[str]) -> list[Trial]:
    trials: list[Trial] = []
    for index, protocol in enumerate(protocols):
        task_dir = root / "tasks" / protocol
        config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
        env = {**os.environ, **config["environment"].get("env", {})}
        for control in controls:
            host = root / "trials" / protocol / control
            host.mkdir(parents=True)
            project = f"{run_id}-{index}-{control}"
            trials.append(Trial(protocol, control, task_dir, host, project, config, env))
    return trials


def _options(args: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    valid = {"--protocol": PROTOCOLS, "--control": tuple(CONTROLS)}
    chosen: dict[str, list[str]] = {flag: [] for flag in valid}
    if len(args) % 2 or len(args) > MAX_ARGS:
        raise ValueError(USAGE)
    for flag, value in zip(args[::2], args[1::2], strict=True):
        if flag not in valid or value not in valid[flag] or value in chosen[flag]:
            raise ValueError(USAGE)
        chosen[flag].append(value)
    return tuple(chosen["--protocol"] or PROTOCOLS), tuple(chosen["--control"] or CONTROLS)


def _terminate(signum: int, frame: FrameType | None) -> NoReturn:
    raise SystemExit(128 + signum)


def _smoke(root: Path, run_id: str, protocols: Sequence[str], controls: Sequence[str]) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    try:
        task = fixture_catalog().select()
        for protocol in protocols:
            task_dir = root / "tasks" / protocol
            generate_bundle(task, protocol, PROFILE, task_dir)
            _audit(task_dir)
        for trial in _trials(root, run_id, protocols, controls):
            failures.extend(_run_trial(trial))
    except Exception as error:
        failures.append(_failure("all", "preflight", error))
    finally:
        failures.extend(_failure("all", "stray", name) for name in _stray(run_id))
    return failures


def main(argv: Sequence[str] | None = None) -> int:
    protocols, controls = _options(list(sys.argv[1:] if argv is None else argv))
    if shutil.which("docker") is None or _run(["docker", "info"], timeout=60.0, check=False).returncode:
        print("error: Docker is not available; the smoke is unmeasured, not a pass", file=sys.stderr)
        return 2
    if shutil.which("harbor-audit") is None:
        print("error: harbor-audit is not available; the smoke is unmeasured, not a pass", file=sys.stderr)
        return 2
    run_id = f"{PREFIX}-{secrets.token_hex(4)}"
    previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        with tempfile.TemporaryDirectory(prefix="ah-docker-smoke-", ignore_cleanup_errors=True) as raw:
            failures = _smoke(Path(raw).resolve(), run_id, protocols, controls)
    finally:
        signal.signal(signal.SIGTERM, previous)
    for failure in failures:
        print(json.dumps(failure, sort_keys=True), file=sys.stderr)
    if failures:
        print(f"asyncode_harbor.docker_smoke: {len(failures)} failure(s) in run {run_id}", file=sys.stderr)
        return 1
    print(
        f"asyncode_harbor.docker_smoke: {len(protocols)} protocols x {len(controls)} controls "
        f"({', '.join(controls)}) passed in real Docker Compose with a separate no-network verifier; "
        f"strict-isolation preflight 0 findings on {len(protocols)} bundles; "
        "0 stray containers, networks, volumes or images."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
