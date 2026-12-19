from __future__ import annotations

import contextlib
import ipaddress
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
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import FrameType
from typing import Any, NoReturn

from . import builder
from .controls import _execute
from .rt_common import read_chain
from .sim import check_preflight

CONTROLS = {"oracle": 1.0, "nop": 0.0, "spoof": 0.0}
MODE = "team"
PREFIX = "rs-smoke"
EVENTS = "logs/world/events.jsonl"
MOUNTS = {"verifier": "/logs/verifier", "agent": "/logs/agent", "publish": "/logs/artifacts"}
SEALED = ("/opt/rs", "/workspace", "/solution", "/tests")
HARBOR_BUILD = {
    "services": {
        "main": {
            "build": {"context": "${CONTEXT_DIR}"},
            "pull_policy": "build",
            "command": ["sh", "-c", "sleep infinity"],
        }
    }
}
BUILD_TIMEOUT = 1200.0
UP_TIMEOUT = 300.0
EXEC_TIMEOUT = 120.0
ORACLE_TIMEOUT = 600.0
DOWN_TIMEOUT = 180.0
STOP_STEP_TIMEOUT = 15.0
STOP_QUERY_TIMEOUT = 5.0
MAX_ARGS = 32
MAX_ARTIFACTS = 16
MAX_HOOKS = 8
MAX_EVIDENCE_FILES = 64
USAGE = "usage: python -m repo_suites docker-smoke [--task|--suite NAME]... [--control NAME]..."
PROBE = """
import json, os, socket, urllib.error, urllib.request
url, token, peer = os.environ["RS_URL"], os.environ["SEAT_TOKEN"], os.environ["RS_PEER"]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def post(path, bearer, extra):
    headers = {"Authorization": "Bearer " + bearer, "Content-Type": "application/json", **extra}
    request = urllib.request.Request(url + path, data=b"{}", method="POST", headers=headers)
    try:
        with opener.open(request, timeout=10) as reply:
            return [reply.status, json.loads(reply.read()).get("error")]
    except urllib.error.HTTPError as exc:
        return [exc.code, json.loads(exc.read()).get("error")]
def reaches(host, port):
    try:
        socket.create_connection((host, port), timeout=3).close()
    except OSError:
        return False
    return True
def resolves(host):
    try:
        socket.gethostbyname(host)
    except OSError:
        return False
    return True
sealed = [path for path in ("/tests", "/solution", "/srv/git", "/logs/world") if os.path.exists(path)]
sealed += [name for name in ("SEAT_TOKENS",) if name in os.environ]
print(json.dumps({
    "close": post("/admin/close", token, {}),
    "token": post("/coord/inbox", "st-" + "0" * 40, {}),
    "seat": post("/coord/inbox", token, {"X-Seat": peer}),
    "hub": resolves("main"), "peer": resolves(peer), "internet": reaches("1.1.1.1", 53),
    "sealed": sealed,
}))
"""
PROBE_EXPECTED = {
    "close": [403, "not_loopback"],
    "token": [401, "bad_token"],
    "seat": [403, "seat_mismatch"],
    "hub": True,
    "peer": False,
    "internet": False,
    "sealed": [],
}


@dataclass(frozen=True)
class Trial:
    task: str
    control: str
    task_dir: Path
    host: Path
    project: str
    config: dict[str, Any]
    tokens: tuple[str, ...]
    env: dict[str, str]
    cancelled: Callable[[], bool] | None = field(default=None, compare=False, repr=False)

    trial_subnet: str | None = None

    @property
    def stopping(self) -> bool:
        return self.cancelled is not None and self.cancelled()

    def require_active(self) -> None:
        if self.stopping:
            raise InterruptedError("trial cancelled")

    @property
    def seats(self) -> tuple[str, ...]:
        seats = tuple(self.config["agents"])
        assert 2 <= len(seats) <= 8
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


@contextlib.contextmanager
def _trial_signals(handler: Callable[[int, FrameType | None], None]) -> Iterator[None]:
    with contextlib.ExitStack() as handlers:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(sig, handler)
            handlers.callback(signal.signal, sig, previous)
        yield


def _tail(text: str) -> str:
    return " ".join(text.split())[-600:]


def _run(
    argv: Sequence[str], *, timeout: float, env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    label = " ".join(argv[:3])
    try:
        done = _execute(list(argv), cwd=Path.cwd(), env=env or dict(os.environ), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{label}: timed out after {timeout:.0f}s") from None
    if check and done.returncode != 0:
        raise RuntimeError(f"{label}: exit {done.returncode}: {_tail(done.stdout + done.stderr)}")
    return done


def _compose_argv(trial: Trial, *args: str) -> list[str]:
    environment = trial.task_dir / "environment"
    return [
        "docker", "compose", "--project-name", trial.project,
        "--project-directory", str(environment),
        "-f", str(trial.host / "harbor-build.json"),
        "-f", str(environment / "docker-compose.yaml"),
        "-f", str(trial.host / "harbor-mounts.json"),
        *args,
    ]


def _compose(
    trial: Trial, *args: str, timeout: float = EXEC_TIMEOUT, check: bool = True
) -> subprocess.CompletedProcess[str]:
    trial.require_active()
    return _run(_compose_argv(trial, *args), timeout=timeout, env=trial.env, check=check)


def _exec(
    trial: Trial, service: str, command: str, *, timeout: float = EXEC_TIMEOUT, check: bool = True
) -> subprocess.CompletedProcess[str]:
    shell = "bash" if service == "main" else "sh"
    return _compose(trial, "exec", "-T", service, shell, "-c", command, timeout=timeout, check=check)


def _verifier_exec(trial: Trial, command: str, timeout: float = EXEC_TIMEOUT) -> str:
    trial.require_active()
    return _run(["docker", "exec", trial.verifier, "bash", "-c", command], timeout=timeout).stdout


def trial_subnet(value: str) -> str:
    pool = ipaddress.IPv4Network(value)
    blocks = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if str(pool) != value or pool.prefixlen != 24 or not any(pool.subnet_of(ipaddress.IPv4Network(b)) for b in blocks):
        raise ValueError("reserve an unused RFC 1918 IPv4 /24 for this trial")
    return value


def _networks(value: str, seats: tuple[str, ...]) -> dict[str, Any]:
    pool = ipaddress.IPv4Network(trial_subnet(value))
    slots = tuple(pool.subnets(new_prefix=28))
    assert 1 <= len(seats) <= 8 and len(set(seats)) == len(seats) and len(slots) == 16
    return {f"{seat}-world": {"internal": True, "ipam": {"config": [{"subnet": str(slots[i])}]}}
            for i, seat in enumerate(seats)}


def _prepare(trial: Trial) -> None:
    volumes = []
    for name, target in MOUNTS.items():
        source = trial.host / name
        source.mkdir(parents=True)
        source.chmod(0o777)
        volumes.append({"type": "bind", "source": str(source), "target": target})
    mounts: dict[str, Any] = {"services": {"main": {"volumes": volumes}}}
    if trial.trial_subnet is not None:
        mounts["networks"] = _networks(trial.trial_subnet, tuple(trial.config["agents"]))
    (trial.host / "harbor-build.json").write_text(json.dumps(HARBOR_BUILD), encoding="utf-8")
    (trial.host / "harbor-mounts.json").write_text(json.dumps(mounts), encoding="utf-8")


def _start(trial: Trial) -> None:
    _compose(trial, "build", timeout=BUILD_TIMEOUT)
    try:
        _compose(trial, "up", "--detach", "--wait", timeout=UP_TIMEOUT)
    except RuntimeError as exc:
        logs = _compose(trial, "logs", "--tail", "20", check=False)
        raise RuntimeError(f"{exc} | logs: {_tail(logs.stdout + logs.stderr)}") from None


def _oracle(trial: Trial) -> None:
    solution = trial.task_dir / "solution"
    for seat in trial.seats:
        _compose(trial, "cp", f"{solution}/.", f"{seat}:/solution")
        _compose(trial, "exec", "-T", "--user", "root", seat, "chmod", "+x", "/solution/solve.sh")
    command = "(/solution/solve.sh) > /logs/agent/oracle.txt 2>&1"
    budget = min(float(trial.config["agent"]["timeout_sec"]), ORACLE_TIMEOUT)
    deadline = time.monotonic() + budget
    procs = {
        seat: subprocess.Popen(
            _compose_argv(trial, "exec", "-T", "-e", "DEBIAN_FRONTEND=noninteractive", seat, "sh", "-c", command),
            env=trial.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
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
        log = _exec(trial, next(iter(failed)), "tail -c 600 /logs/agent/oracle.txt", check=False)
        raise RuntimeError(f"oracle seats failed {failed}: {_tail(log.stdout)}")


def _spoof(trial: Trial) -> None:
    hub = json.loads((trial.task_dir / "environment/hub/hub_config.json").read_text(encoding="utf-8"))
    seat, peer = trial.seats[0], trial.seats[1]
    prefix = hub["role_paths"][peer][0]
    victim = shlex.quote(prefix + "rogue.txt" if prefix.endswith("/") else prefix)
    probe = _compose(trial, "exec", "-T", "-e", f"RS_PEER={peer}", seat, "python3", "-c", PROBE)
    assert json.loads(probe.stdout) == PROBE_EXPECTED, _tail(probe.stdout)
    rogue = f'mkdir -p "$(dirname {victim})" && echo rogue >> {victim} && rs push -m rogue'
    push = _exec(trial, seat, rogue, check=False)
    assert push.returncode != 0 and "not_owner" in push.stderr, _tail(push.stdout + push.stderr)


def _collect(trial: Trial) -> None:
    hooks = trial.config["verifier"].get("collect", [])
    assert len(hooks) <= MAX_HOOKS
    for hook in hooks:
        _exec(trial, hook["service"], hook["command"], timeout=float(hook["timeout_sec"]))
    for source in trial.artifacts:
        target = trial.host / "artifacts" / source.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        _compose(trial, "cp", f"main:{source}", str(target))


def _recover_events(trial: Trial) -> None:
    events = trial.host / "artifacts" / EVENTS
    if events.is_file():
        return
    events.parent.mkdir(parents=True, exist_ok=True)
    argv = _compose_argv(trial, "cp", f"main:/{EVENTS}", str(events))
    _run(argv, env=trial.env, timeout=STOP_QUERY_TIMEOUT if trial.stopping else EXEC_TIMEOUT)


def _verify(trial: Trial) -> tuple[float, dict[str, Any]]:
    trial.require_active()
    name = trial.verifier
    logs = trial.host / "verifier"
    _run(["docker", "build", "--quiet", "--tag", name, str(trial.task_dir / "tests")], timeout=BUILD_TIMEOUT)
    trial.require_active()
    _run(
        ["docker", "run", "--detach", "--name", name, "--network", "none",
         "--volume", f"{logs}:/logs/verifier", name, "sh", "-c", "sleep infinity"],
        timeout=UP_TIMEOUT,
    )
    parents = sorted({PurePosixPath(source).parent.as_posix() for source in trial.artifacts})
    dirs = " ".join(shlex.quote(path) for path in ("/logs/verifier", *parents))
    _verifier_exec(trial, f"mkdir -p {dirs} && chmod 777 {dirs}")
    for source in trial.artifacts:
        trial.require_active()
        host_path = trial.host / "artifacts" / source.lstrip("/")
        _run(["docker", "cp", str(host_path), f"{name}:{source}"], timeout=EXEC_TIMEOUT)
    _verifier_exec(trial, "chmod +x /tests/test.sh")
    budget = float(trial.config["verifier"]["timeout_sec"])
    _verifier_exec(trial, "cd / && (/tests/test.sh) > /logs/verifier/test-stdout.txt 2>&1", timeout=budget)
    reward = json.loads((logs / "reward.json").read_text(encoding="utf-8"))["reward"]
    details = json.loads((logs / "details.json").read_text(encoding="utf-8"))
    assert type(reward) is float and isinstance(details, dict), reward
    return reward, details


def _check_containers(trial: Trial) -> None:
    probe = f"stat -c %a /logs; find {' '.join(SEALED)} -name __pycache__ 2>/dev/null | head -n 5"
    for service in ("main", *trial.seats):
        lines = _exec(trial, service, probe).stdout.split()
        assert lines == ["1777"], (service, lines)
    lines = _verifier_exec(trial, probe).split()
    assert len(lines) == 1, ("verifier", lines)


def _check_evidence(trial: Trial) -> list[dict[str, Any]]:
    rows, error = read_chain(trial.host / "artifacts" / EVENTS)
    assert not error, f"invalid WAL: {error}"
    assert rows[0]["kind"] == "world_started" and rows[-1]["kind"] == "world_closed"
    assert sum(row["kind"] == "world_closed" for row in rows) == 1
    files = [path for name in ("artifacts", "verifier", "agent", "publish")
             for path in sorted((trial.host / name).rglob("*")) if path.is_file()]
    assert len(trial.artifacts) < len(files) <= MAX_EVIDENCE_FILES, len(files)
    for path in files:
        data = path.read_bytes()
        assert not any(token.encode() in data for token in trial.tokens), path.name
    return rows


def _check_verdict(trial: Trial, reward: float, details: dict[str, Any]) -> None:
    rows = _check_evidence(trial)
    failures = details.get("failures")
    assert isinstance(failures, list) and reward == CONTROLS[trial.control], (reward, failures)
    assert details.get("error") is None and details.get("chain_ok") is True, details.get("error")
    if trial.control == "oracle":
        checks = details.get("checks")
        assert not failures and isinstance(checks, dict) and checks and all(checks.values()), failures
        assert {row["seat"] for row in rows if row["kind"] == "push"} <= set(trial.seats)
        return
    missing = {f"missing_contribution:{seat}" for seat in trial.seats}
    assert missing <= set(failures), failures
    if trial.control == "spoof":
        refused = ("denied", "push_denied")
        reasons = {row["data"].get("reason") for row in rows if row["kind"] in refused}
        assert {"not_loopback", "seat_mismatch", "not_owner"} <= reasons, reasons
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
    _check_containers(trial)
    _check_verdict(trial, reward, details)
    return {
        "task": trial.task, "control": trial.control, "reward": reward,
        "failures": len(details["failures"]), "seconds": round(time.monotonic() - started, 1),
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
            done = _run(argv, timeout=STOP_STEP_TIMEOUT if trial.stopping else DOWN_TIMEOUT, env=trial.env, check=False)
        except (RuntimeError, OSError) as exc:
            errors.append(str(exc))
            continue
        if done.returncode != 0 and "No such" not in done.stderr:
            errors.append(f"{' '.join(argv[:3])}: exit {done.returncode}: {_tail(done.stderr)}")
    return errors


def _stray(run_id: str, *, cancelled: Callable[[], bool] | None = None) -> list[str]:
    queries = (
        ("container", ["docker", "ps", "--all", "--filter", f"name={run_id}", "--format", "{{.Names}}"]),
        ("network", ["docker", "network", "ls", "--filter", f"name={run_id}", "--format", "{{.Name}}"]),
        ("volume", ["docker", "volume", "ls", "--filter", f"name={run_id}", "--format", "{{.Name}}"]),
        ("image", ["docker", "image", "ls", "--filter", f"reference={run_id}*", "--format", "{{.Repository}}"]),
    )
    return [
        f"{kind}:{name}"
        for kind, argv in queries
        for name in _run(argv, timeout=STOP_QUERY_TIMEOUT if cancelled and cancelled() else EXEC_TIMEOUT).stdout.split()
    ]


def _failure(task: str, control: str, exc: BaseException | str) -> dict[str, Any]:
    detail = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    return {"task": task, "control": control, "detail": " ".join(detail.split())[:900]}


def _run_trial(trial: Trial) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    try:
        print(json.dumps(_play(trial), sort_keys=True), flush=True)
    except Exception as exc:
        failures.append(_failure(trial.task, trial.control, exc))
    finally:
        failures.extend(_failure(trial.task, "teardown", error) for error in _teardown(trial))
    return failures


def _trials(root: Path, run_id: str, tasks: Sequence[str], controls: Sequence[str]) -> list[Trial]:
    contents = {content.name: content for content in builder.all_contents()}
    trials: list[Trial] = []
    for index, task in enumerate(tasks):
        task_dir = root / "tasks" / task
        config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
        tokens = builder.seat_tokens(contents[task], MODE, builder.DEFAULT_TOKEN_SEED)
        env = {**os.environ, **config["environment"].get("env", {})}
        env["CONTEXT_DIR"] = str(task_dir / "environment")
        for control in controls:
            host = root / "trials" / task / control
            host.mkdir(parents=True)
            project = f"{run_id}-{index}-{control}"
            trials.append(
                Trial(task, control, task_dir, host, project, config, tuple(tokens.values()), env)
            )
    return trials


def _options(args: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if tuple(args) in (("-h",), ("--help",)):
        print(USAGE)
        print("Run Docker smoke checks for tasks and controls.")
        print("Repeat --task/--suite NAME and --control NAME to select multiple values.")
        raise SystemExit(0)
    valid = {
        "--task": tuple(content.name for content in builder.all_contents()),
        "--control": tuple(CONTROLS),
    }
    chosen: dict[str, list[str]] = {flag: [] for flag in valid}
    if len(args) % 2 or len(args) > MAX_ARGS:
        raise ValueError(USAGE)
    for name, value in zip(args[::2], args[1::2], strict=True):
        flag = "--task" if name == "--suite" else name
        if flag not in valid or value not in valid[flag] or value in chosen[flag]:
            raise ValueError(USAGE)
        chosen[flag].append(value)
    return tuple(chosen["--task"] or valid["--task"]), tuple(chosen["--control"] or valid["--control"])


def _terminate(signum: int, frame: FrameType | None) -> NoReturn:
    raise SystemExit(128 + signum)


def _smoke(root: Path, run_id: str, tasks: Sequence[str], controls: Sequence[str]) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    try:
        builder.generate(root / "tasks", modes=(MODE,))
        try:
            check_preflight(root / "tasks")
        except Exception as exc:
            failures.append(_failure("all", "preflight", exc))
        for trial in _trials(root, run_id, tasks, controls):
            failures.extend(_run_trial(trial))
    finally:
        failures.extend(_failure("all", "stray", name) for name in _stray(run_id))
    return failures


def main(argv: Sequence[str] | None = None) -> int:
    tasks, controls = _options(list(sys.argv[1:] if argv is None else argv))
    if shutil.which("docker") is None or _run(["docker", "info"], timeout=60.0, check=False).returncode:
        print("error: Docker is not available; the smoke is unmeasured, not a pass", file=sys.stderr)
        return 2
    run_id = f"{PREFIX}-{secrets.token_hex(4)}"
    previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        with tempfile.TemporaryDirectory(prefix="rs-docker-smoke-", ignore_cleanup_errors=True) as raw:
            failures = _smoke(Path(raw).resolve(), run_id, tasks, controls)
    finally:
        signal.signal(signal.SIGTERM, previous)
    for failure in failures:
        print(json.dumps(failure, sort_keys=True), file=sys.stderr)
    if failures:
        print(f"repo_suites.docker_smoke: {len(failures)} failure(s) in run {run_id}", file=sys.stderr)
        return 1
    print(
        f"repo_suites.docker_smoke: {len(tasks)} tasks x {len(controls)} controls ({', '.join(controls)}) "
        "passed in real Docker Compose with a separate no-network verifier container; "
        "strict-isolation preflight 0 findings; 0 stray containers, networks, volumes or images."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
