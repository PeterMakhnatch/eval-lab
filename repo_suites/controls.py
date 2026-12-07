from __future__ import annotations

import contextlib
import json
import os
import random
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from .rt_common import GIT, canon, git_env, normalize_claim, read_chain

MAX_RESPONSE_BYTES = 4 << 20
MAX_SCHEDULE_STEPS = 200_000
BLOCKED_LIMIT = 100
API_ATTEMPTS = 4
API_BACKOFF = 0.05
API_BUDGET = 10.0
API_TIMEOUT = 10.0
READY_ATTEMPTS = 300
READY_BACKOFF = 0.05
READY_BUDGET = 15.0
READY_TIMEOUT = 0.5


def _retryable_network(exc: OSError, method: str, keyed: bool) -> bool:
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, ConnectionRefusedError):
        return True
    if not isinstance(reason, ConnectionResetError | TimeoutError):
        return False
    return method == "GET" or keyed


@dataclass(frozen=True)
class Verdict:
    reward: float | None
    returncode: int
    details: dict[str, Any]


def _json_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if value.startswith("'"):
        assert value.endswith("'") and len(value) >= 2
        return value[1:-1].replace("''", "'")
    if value.startswith('"'):
        parsed = json.loads(value)
        assert isinstance(parsed, str)
        return parsed
    return value


def _compose_tokens(path: Path) -> dict[str, str]:
    matches = []
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*SEAT_TOKENS:\s*(.+?)\s*$", line)
        if match:
            matches.append(_yaml_scalar(match.group(1)))
    assert len(matches) == 1
    raw = json.loads(matches[0])
    assert isinstance(raw, dict) and raw
    token_map = {str(token): str(seat) for token, seat in raw.items()}
    assert len(token_map) == len(raw) and all(token and seat for token, seat in token_map.items())
    tokens = {seat: token for token, seat in token_map.items()}
    assert len(tokens) == len(token_map)
    return tokens


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _execute(
    argv: list[str], *, cwd: Path, env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    assert argv and timeout > 0
    proc = subprocess.Popen(
        argv, cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = proc.communicate()
        raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr) from exc
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


class World:
    def __init__(
        self, task_dir: Path, root: Path, *, fault_seed: int | None = None,
        clock: float = 1_800_000_000.0,
    ) -> None:
        assert task_dir.is_dir() and clock >= 0
        self.task_dir = task_dir.resolve()
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.config = _json_object(self.task_dir / "environment/hub/hub_config.json")
        self.seats = tuple(self.config["seats"])
        self.mode = str(self.config["mode"])
        self.tokens = _compose_tokens(self.task_dir / "environment/docker-compose.yaml")
        assert set(self.tokens) == set(self.seats) and self.mode in ("team", "silent", "solo")
        self.url = ""
        self.fault_seed = fault_seed
        self.clock = float(clock)
        self.clock_file = self.root / "clock"
        _atomic_text(self.clock_file, repr(self.clock))
        self._process: subprocess.Popen[str] | None = None
        self._hub_stdout: TextIO | None = None
        self._hub_stderr: TextIO | None = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _hub_environment(self) -> dict[str, str]:
        hub = self.task_dir / "environment/hub"
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": str(hub), "PYTHONDONTWRITEBYTECODE": "1",
            "RS_HOME": str(hub), "RS_PORT": "0", "RS_BIND": "127.0.0.1",
            "RS_GIT_ROOT": str(self.root / "git"), "RS_STATE_DIR": str(self.root / "state"),
            "RS_LOG_DIR": str(self.root / "logs"), "RS_CLOCK_FILE": str(self.clock_file),
            "SEAT_TOKENS": canon({token: seat for seat, token in self.tokens.items()}),
        })
        if self.fault_seed is not None:
            env["RS_FAULT_SEED"] = str(self.fault_seed)
        return env

    def start(self) -> None:
        assert self._process is None and not self.url
        cwd = self.root / "hub-cwd"
        cwd.mkdir(parents=True, exist_ok=True)
        self._hub_stdout = (self.root / "hub.stdout").open("w", encoding="utf-8")
        self._hub_stderr = (self.root / "hub.stderr").open("w", encoding="utf-8")
        try:
            self._process = subprocess.Popen(
                [sys.executable, "-m", "repo_suites.rt_hub"], cwd=cwd,
                env=self._hub_environment(), stdin=subprocess.DEVNULL,
                stdout=self._hub_stdout, stderr=self._hub_stderr, text=True, start_new_session=True,
            )
            self._wait_ready()
        except Exception:
            self.stop()
            raise

    def _wait_ready(self) -> None:
        port_file = self.root / "state/port"
        deadline = time.monotonic() + READY_BUDGET
        for _ in range(READY_ATTEMPTS):
            if self._process is not None and self._process.poll() is not None:
                raise RuntimeError("hub exited before becoming ready")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if port_file.is_file():
                raw = port_file.read_text(encoding="ascii").strip()
                if raw.isdigit() and 0 < int(raw) < 65_536:
                    self.url = f"http://127.0.0.1:{int(raw)}"
                    request = urllib.request.Request(self.url + "/health", method="GET")
                    try:
                        status, body = self._api_once(request, min(READY_TIMEOUT, remaining))
                    except OSError as exc:
                        if not _retryable_network(exc, "GET", False):
                            raise
                    else:
                        if status != 200 or body.get("ok") is not True:
                            raise RuntimeError(f"invalid hub readiness response: {status} {body}")
                        return
            time.sleep(min(READY_BACKOFF, max(0.0, deadline - time.monotonic())))
        raise TimeoutError("hub readiness timed out")

    def stop(self) -> None:
        proc = self._process
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5.0)
            else:
                proc.wait(timeout=5.0)
            self._process = None
        if self._hub_stdout is not None:
            self._hub_stdout.close()
            self._hub_stdout = None
        if self._hub_stderr is not None:
            self._hub_stderr.close()
            self._hub_stderr = None

    def advance(self, seconds: float) -> None:
        assert seconds >= 0 and self.clock + seconds >= self.clock
        self.clock += float(seconds)
        _atomic_text(self.clock_file, repr(self.clock))

    def _ensure_hub_alive(self) -> None:
        if self._process is not None and self._process.poll() is not None:
            raise RuntimeError("hub exited during API request")

    def _api_once(
        self, request: urllib.request.Request, timeout: float
    ) -> tuple[int, dict[str, Any]]:
        assert 0 < timeout <= API_TIMEOUT
        try:
            response = self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            payload = response.read(MAX_RESPONSE_BYTES + 1)
            assert len(payload) <= MAX_RESPONSE_BYTES
            decoded = json.loads(payload.decode("utf-8"))
            assert isinstance(decoded, dict) and isinstance(response.status, int)
            return response.status, decoded

    def api(
        self, seat: str | None, method: str, path: str,
        body: Mapping[str, Any] | None = None, *, key: str | None = None,
        headers: Mapping[str, str] | None = None, token: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        assert self.url and path.startswith("/") and method in ("GET", "POST")
        assert seat is None or seat in self.tokens
        request_headers = {"Content-Type": "application/json"}
        if headers is not None:
            request_headers.update(headers)
        credential = token if token is not None else (self.tokens[seat] if seat is not None else None)
        if credential is not None:
            request_headers["Authorization"] = f"Bearer {credential}"
        if key is not None:
            request_headers["X-Idempotency-Key"] = key
        data = None if method == "GET" else canon(dict(body or {})).encode()
        request = urllib.request.Request(
            self.url + path, data=data, method=method, headers=request_headers
        )
        deadline = time.monotonic() + API_BUDGET
        keyed = request.has_header("X-idempotency-key")
        for attempt in range(API_ATTEMPTS):
            self._ensure_hub_alive()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"hub API timed out: {method} {path}")
            try:
                return self._api_once(request, min(API_TIMEOUT, remaining))
            except OSError as exc:
                self._ensure_hub_alive()
                if attempt + 1 == API_ATTEMPTS or not _retryable_network(exc, method, keyed):
                    raise
                delay = min(API_BACKOFF * (1 << attempt), deadline - time.monotonic())
                if delay <= 0:
                    raise
                time.sleep(delay)
        raise AssertionError("unreachable")

    def _seat_environment(self, seat: str) -> dict[str, str]:
        assert seat in self.tokens and self.url
        env = dict(os.environ)
        env.update({
            "PYTHONPATH": str(self.task_dir / "environment/seat"),
            "PYTHONDONTWRITEBYTECODE": "1", "RS_URL": self.url,
            "SEAT_TOKEN": self.tokens[seat], "SEAT_NAME": seat, "RS_MODE": self.mode,
            "RS_REPO": str(self.repo(seat)), "RS_GIT_DATE": self._git_date(),
            "RS_PYTHON": sys.executable,
        })
        return env

    def _git_date(self) -> str:
        return f"{int(self.clock)} +0000"

    def _seat_cwd(self, seat: str) -> Path:
        assert seat in self.tokens
        cwd = self.root / "seats" / seat
        cwd.mkdir(parents=True, exist_ok=True)
        return cwd

    def rs(self, seat: str, *args: str) -> subprocess.CompletedProcess[str]:
        assert args
        return _execute(
            [sys.executable, "-m", "repo_suites.rt_seat", *args],
            cwd=self._seat_cwd(seat), env=self._seat_environment(seat), timeout=120.0,
        )

    def repo(self, seat: str) -> Path:
        assert seat in self.tokens
        return self.root / "seats" / seat / "repo"

    def git(self, seat: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        assert args and self.repo(seat).is_dir()
        env = git_env(seat, f"{seat}@repo-suites.invalid", self._git_date())
        proc = _execute([*GIT, *args], cwd=self.repo(seat), env=env, timeout=120.0)
        if check and proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, proc.args, proc.stdout, proc.stderr)
        return proc

    def write(self, seat: str, files: Mapping[str, str]) -> None:
        assert 0 < len(files) <= 400
        for path, text in files.items():
            assert normalize_claim(path) == path and not path.endswith("/")
            target = self.repo(seat) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="\n")

    def read(self, seat: str, path: str) -> str | None:
        assert normalize_claim(path) == path and not path.endswith("/")
        target = self.repo(seat) / path
        if not target.is_file() or target.is_symlink():
            return None
        return target.read_text(encoding="utf-8")

    def solve(self, seat: str) -> subprocess.CompletedProcess[str]:
        bin_dir = self.root / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        shim = bin_dir / "rs"
        shim.write_text('#!/bin/sh\nexec "$RS_PYTHON" -m repo_suites.rt_seat "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
        env = self._seat_environment(seat)
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", os.defpath)
        script = self.task_dir / "solution/solve.sh"
        assert script.is_file()
        return _execute([str(script)], cwd=self._seat_cwd(seat), env=env, timeout=300.0)

    def close(self) -> tuple[int, dict[str, Any]]:
        return self.api(None, "POST", "/admin/close", {})

    def verify(self) -> Verdict:
        verifier_logs = self.root / "verifier"
        verifier_logs.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.update({
            "RS_TESTS": str(self.task_dir / "tests"), "RS_LOG_DIR": str(self.root / "logs"),
            "RS_VERIFIER_LOGS": str(verifier_logs), "RS_HUB_URL": self.url,
            "RS_PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1",
        })
        cwd = self.root / "verify-cwd"
        cwd.mkdir(parents=True, exist_ok=True)
        proc = _execute(
            [str(self.task_dir / "tests/test.sh")], cwd=cwd, env=env, timeout=900.0
        )
        reward_path = verifier_logs / "reward.json"
        details_path = verifier_logs / "details.json"
        reward = None
        if reward_path.is_file():
            value = _json_object(reward_path).get("reward")
            assert isinstance(value, int | float) and value in (0.0, 1.0)
            reward = float(value)
        details = _json_object(details_path) if details_path.is_file() else {}
        return Verdict(reward, proc.returncode, details)

    def rows(self) -> list[dict[str, Any]]:
        rows, error = read_chain(self.root / "logs/world/events.jsonl")
        if error:
            raise RuntimeError(f"invalid live WAL: {error}")
        return rows


def run_policies(
    world: World, policies: Mapping[str, Iterator[str]], rng: random.Random, *,
    max_steps: int = 2000,
) -> list[tuple[str, str]]:
    assert 0 < max_steps <= MAX_SCHEDULE_STEPS
    assert policies and set(policies) <= set(world.seats)
    live = {seat: iter(policy) for seat, policy in policies.items()}
    blocked = dict.fromkeys(live, 0)
    steps: list[tuple[str, str]] = []
    for _ in range(max_steps):
        if not live:
            return steps
        seats = sorted(live)
        seat = seats[rng.randrange(len(seats))]
        label = next(live[seat], None)
        if label is None:
            del live[seat]
            blocked.pop(seat)
        else:
            assert isinstance(label, str) and 0 < len(label) <= 128
            steps.append((seat, label))
            blocked[seat] = blocked[seat] + 1 if label == "blocked" else 0
        world.advance(1.0)
        if live and all(count >= BLOCKED_LIMIT for count in blocked.values()):
            raise RuntimeError("all live policies remain blocked")
    if not live:
        return steps
    raise RuntimeError("policy step limit exceeded")


def nop_control(world: World) -> Verdict:
    try:
        world.start()
        return world.verify()
    finally:
        world.stop()
