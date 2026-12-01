#!/usr/bin/env python3
from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

_WHEEL_NAME = "harbor_audit-0.1.0-py3-none-any.whl"
_DIST_INFO = "harbor_audit-0.1.0.dist-info"
_COMMAND_TIMEOUT_S = 90
_SIM_TIMEOUT_S = 600
_MAX_PACKAGE_FILES = 512
_MAX_ERROR_CHARS = 1_200
_METADATA = """Metadata-Version: 2.1
Name: harbor-audit
Version: 0.1.0
Requires-Python: >=3.12

"""
_WHEEL = """Wheel-Version: 1.0
Generator: harbor-audit-standalone
Root-Is-Purelib: true
Tag: py3-none-any

"""
_ENTRY_POINTS = """[console_scripts]
harbor-audit = worldwatch.cli:main_audit
worldwatch = worldwatch.cli:main
"""
_DISTRIBUTION_CHECK = """import importlib.metadata as m
names = {str(d.metadata.get('Name', '')).lower() for d in m.distributions()}
assert names == {'harbor-audit', 'pip'}, sorted(names)
assert not m.requires('harbor-audit'), m.requires('harbor-audit')
"""
_FIXTURE_SCRIPT = """from pathlib import Path
from random import Random
from seatcore.agent_system import detect_agent_system_trial, load_agent_system_bundle
from worldwatch._sim_agent_system import write_agent_system_trial
from worldwatch._sim_cooper_audit import _write_cooper_trial
from worldwatch.sim_fixture import write_bespoke_trial, write_olam_trial
root = Path.cwd().parent
for index, mode in enumerate(('solo', 'silent', 'talk_clean')):
    _write_cooper_trial(root / 'cooper', mode, Random(8100 + index))
write_bespoke_trial(root / 'bespoke' / 'trial', trial_name='bespoke-standalone')
agent_system = root / 'agent_system'
write_agent_system_trial(agent_system, topology='swarm', seed=4299)
assert detect_agent_system_trial(agent_system)
bundle = load_agent_system_bundle(agent_system)
assert bundle['system_name'] == 'swarm', bundle['system_name']
assert bundle['events'] and bundle['agents'], bundle
assert not bundle['errors'] and not bundle['events_bad_lines'], bundle
for index in range(1, 7):
    name = f'probe_v1__ctrl__i{index:02d}__Aa11Bb2'
    write_olam_trial(root / 'shakeout' / name, trial_name=name, reward=1.0)
"""
_TASK_TOML = """schema_version = "1.4"
artifacts = ["/logs/world/events.jsonl"]
[task]
name = "standalone/strict-i01"
[metadata]
family = "standalone_v1"
condition = "strict"
instance = 1
[verifier]
timeout_sec = 120.0
environment_mode = "separate"
network_mode = "no-network"
allow_internet = false
[agent]
timeout_sec = 600.0
network_mode = "no-network"
allow_internet = false
budget_enforced = true
allow_unenforced_network = false
[environment]
build_timeout_sec = 600.0
[environment.env]
COMPOSE_BAKE = "false"
[agents.p1]
[agents.p2]
"""
_COMPOSE = """services:
  main:
    command: ["python3", "/world/world.py"]
    networks:
      p1-world:
        aliases: [world]
      p2-world:
        aliases: [world]
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://localhost:8080/health"]
  p1:
    build: ./seat
    networks: [p1-world]
  p2:
    build: ./seat
    networks: [p2-world]
networks:
  p1-world:
    internal: true
  p2-world:
    internal: true
"""
_DOCKERIGNORE = """**/__pycache__
*.pyc
**/.git
**/.env*
**/*.pem
**/*.key
**/tests
**/solution
**/hidden
"""
_LEAKS: dict[str, frozenset[str]] = {
    "unguarded-git": frozenset({"strict-git-hook-guard"}),
    "missing-dockerignore": frozenset({"missing-dockerignore", "strict-dockerignore-hygiene"}),
    "shared-verifier": frozenset({"strict-verifier-not-separate"}),
    "root-privileged": frozenset({"compose-privileged-forbidden", "strict-compose-hardening"}),
    "root-user": frozenset({"strict-root-user"}),
    "logs-non-sticky": frozenset({"strict-logs-sticky-bit"}),
}


class _CspParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.policies: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag.lower() == "meta" and (values.get("http-equiv") or "").lower() == "content-security-policy":
            self.policies.append(values.get("content") or "")


def _success(steps: list[dict[str, Any]], name: str) -> None:
    steps.append({"name": name, "ok": True})


def _failure(steps: list[dict[str, Any]], name: str, detail: str, returncode: int | None = None) -> None:
    item: dict[str, Any] = {"name": name, "ok": False, "detail": detail[-_MAX_ERROR_CHARS:]}
    if returncode is not None:
        item["returncode"] = returncode
    steps.append(item)


def _finish(steps: list[dict[str, Any]]) -> int:
    ok = all(step["ok"] for step in steps)
    print(json.dumps({"ok": ok, "steps": steps}, sort_keys=True, separators=(",", ":")))
    return 0 if ok else 1


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return f"{name},sha256={digest},{len(data)}"


def _package_entries(repo: Path) -> list[tuple[str, bytes]]:
    paths = [*sorted((repo / "seatcore").glob("*.py")), *sorted((repo / "worldwatch").glob("*.py"))]
    paths.append(repo / "worldwatch" / "sim_regressions.json")
    assert 2 < len(paths) <= _MAX_PACKAGE_FILES
    entries: list[tuple[str, bytes]] = []
    for path in paths:
        assert path.is_file()
        entries.append((path.relative_to(repo).as_posix(), path.read_bytes()))
    return entries


def _build_wheel(repo: Path, target: Path) -> int:
    entries = _package_entries(repo)
    entries.extend([
        (f"{_DIST_INFO}/METADATA", _METADATA.encode()),
        (f"{_DIST_INFO}/WHEEL", _WHEEL.encode()),
        (f"{_DIST_INFO}/entry_points.txt", _ENTRY_POINTS.encode()),
    ])
    record_name = f"{_DIST_INFO}/RECORD"
    records = [_record_line(name, data) for name, data in entries]
    records.append(f"{record_name},,")
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
        archive.writestr(record_name, ("\n".join(records) + "\n").encode())
    return len(entries)


def _environment(work: Path) -> dict[str, str]:
    home, tmp = work / "home", work / "tmp"
    home.mkdir()
    tmp.mkdir()
    env = {
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "PYTHONNOUSERSITE": "1",
        "TMPDIR": str(tmp),
    }
    assert "PYTHONPATH" not in env
    return env


def _check_markdown(text: str) -> None:
    assert "\\$" not in text
    assert re.search(r"(?m)^\|.*\|\s*$", text) is not None
    assert re.search(r"(?m)^\|(?:\s*:?-+:?\s*\|)+\s*$", text) is not None


def _check_html(path: Path) -> None:
    parser = _CspParser()
    parser.feed(path.read_text(encoding="utf-8"))
    parser.close()
    assert parser.policies
    for policy in parser.policies:
        assert "default-src" in policy.lower()
        assert "frame-ancestors" not in policy.lower()


def _validate(
    proc: subprocess.CompletedProcess[str],
    *,
    json_stdout: bool,
    markdown_stdout: bool,
    markdown_path: Path | None,
    html_paths: tuple[Path, ...],
    expect_stdout: str | None,
    expect_codes: frozenset[str] | None,
) -> None:
    if expect_stdout is not None:
        assert expect_stdout in proc.stdout
    if json_stdout:
        assert isinstance(json.loads(proc.stdout), dict)
    if expect_codes is not None:
        report = json.loads(proc.stdout)
        codes = {str(item["code"]) for item in report["findings"]}
        assert codes == expect_codes, f"finding codes {sorted(codes)} != {sorted(expect_codes)}"
        assert report["passed"] is (not expect_codes)
    if markdown_stdout:
        _check_markdown(proc.stdout)
    if markdown_path is not None:
        _check_markdown(markdown_path.read_text(encoding="utf-8"))
    for path in html_paths:
        _check_html(path)


def _run(
    steps: list[dict[str, Any]],
    name: str,
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int = _COMMAND_TIMEOUT_S,
    json_stdout: bool = False,
    markdown_stdout: bool = False,
    markdown_path: Path | None = None,
    html_paths: tuple[Path, ...] = (),
    expect_stdout: str | None = None,
    expect_returncode: int = 0,
    expect_codes: frozenset[str] | None = None,
) -> bool:
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _failure(steps, name, str(exc))
        return False
    if proc.returncode != expect_returncode:
        _failure(steps, name, (proc.stderr or proc.stdout).strip(), proc.returncode)
        return False
    try:
        _validate(
            proc,
            json_stdout=json_stdout,
            markdown_stdout=markdown_stdout,
            markdown_path=markdown_path,
            html_paths=html_paths,
            expect_stdout=expect_stdout,
            expect_codes=expect_codes,
        )
    except (AssertionError, OSError, UnicodeError, ValueError) as exc:
        _failure(steps, name, str(exc) or type(exc).__name__)
        return False
    _success(steps, name)
    return True


def _write_strict_task(task: Path) -> None:
    files = {
        "task.toml": _TASK_TOML,
        "instructions/p1.md": "Instruction for p1.\n",
        "instructions/p2.md": "Instruction for p2.\n",
        "environment/Dockerfile": "FROM python:3.13-slim\nCOPY world/ /world/\n",
        "environment/world/world.py": "print('ok')\n",
        "environment/seat/Dockerfile": "FROM python:3.13-slim\n",
        "environment/.dockerignore": _DOCKERIGNORE,
        "environment/seat/.dockerignore": _DOCKERIGNORE,
        "environment/docker-compose.yaml": _COMPOSE,
        "tests/Dockerfile": "FROM python:3.13-slim\nCOPY . /tests/\n",
        "tests/.dockerignore": _DOCKERIGNORE,
        "tests/verify.py": "print('ok')\n",
        "solution/solve.sh": "#!/bin/sh\nexit 0\n",
    }
    assert len(files) == 13
    for relative, text in files.items():
        path = task / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _swap(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (path.name, old)
    path.write_text(text.replace(old, new), encoding="utf-8")


def _write_leaky_task(task: Path, leak: str) -> None:
    assert leak in _LEAKS
    _write_strict_task(task)
    if leak == "unguarded-git":
        source = 'import subprocess\nsubprocess.run(["git", "status"], check=True)\n'
        (task / "tests/unsafe_git.py").write_text(source, encoding="utf-8")
    elif leak == "missing-dockerignore":
        (task / "environment/.dockerignore").unlink()
    elif leak == "shared-verifier":
        _swap(task / "task.toml", 'environment_mode = "separate"', 'environment_mode = "shared"')
    elif leak == "logs-non-sticky":
        _swap(
            task / "environment/Dockerfile",
            "COPY world/ /world/\n",
            "COPY world/ /world/\nRUN mkdir -p /logs/verifier && chmod 775 /logs/verifier\n",
        )
    elif leak == "root-user":
        _swap(task / "environment/Dockerfile", "COPY world/ /world/\n", "COPY world/ /world/\nUSER root\n")
    else:
        _swap(task / "environment/docker-compose.yaml", "  p1:\n", "  p1:\n    privileged: true\n")


def _run_cli_steps(
    steps: list[dict[str, Any]],
    harbor: Path,
    work: Path,
    cwd: Path,
    env: dict[str, str],
) -> None:
    cooper, bespoke, task = work / "cooper", work / "bespoke" / "trial", work / "strict-task"
    agent_system = work / "agent_system"
    out = work / "out"
    out.mkdir()
    _run(steps, "help", [str(harbor), "--help"], cwd=cwd, env=env, expect_stdout="usage:")
    _run(steps, "audit-json", [str(harbor), str(cooper), "--json"], cwd=cwd, env=env, json_stdout=True)
    _run(steps, "audit-agent-system-json", [str(harbor), str(agent_system), "--json"], cwd=cwd, env=env, json_stdout=True)
    _run(steps, "audit-github", [str(harbor), "audit", str(cooper), "--github", "--out", str(out / "x.md")], cwd=cwd, env=env, markdown_path=out / "x.md")
    _run(steps, "diff", [str(harbor), "diff", str(cooper), "--github", "--html", str(out / "d.html")], cwd=cwd, env=env, markdown_stdout=True, html_paths=(out / "d.html",))
    _run(steps, "pace", [str(harbor), "pace", str(cooper), "--github", "--out", str(out / "p.md")], cwd=cwd, env=env, markdown_path=out / "p.md")
    _run(steps, "view-cooper", [str(harbor), "view", str(cooper), "--out", str(out / "v.html")], cwd=cwd, env=env, html_paths=(out / "v.html",))
    _run(steps, "view-bespoke", [str(harbor), "view", str(bespoke), "--out", str(out / "vb.html")], cwd=cwd, env=env, html_paths=(out / "vb.html",))
    _run(steps, "view-agent-system", [str(harbor), "view", str(agent_system), "--out", str(out / "va.html")], cwd=cwd, env=env, html_paths=(out / "va.html",))
    worldwatch = harbor.with_name("worldwatch")
    _run(steps, "detectors-agent-system", [str(worldwatch), "detectors", str(agent_system), "--json"], cwd=cwd, env=env, json_stdout=True)
    strict = [str(harbor), "preflight", "--policy", "strict-isolation"]
    _run(steps, "preflight-strict", [*strict, str(task)], cwd=cwd, env=env, expect_stdout="preflight: PASS")
    _run(steps, "preflight-strict-json", [*strict, str(task), "--json"], cwd=cwd, env=env, json_stdout=True, expect_codes=frozenset())
    for leak, codes in _LEAKS.items():
        argv = [*strict, str(work / "leaky" / leak), "--json"]
        _run(steps, f"preflight-strict-leaky-{leak}", argv, cwd=cwd, env=env, json_stdout=True, expect_returncode=1, expect_codes=codes)
    _run(steps, "shakeout", [str(harbor), "shakeout", "--split", str(work / "shakeout"), "--json"], cwd=cwd, env=env, json_stdout=True)
    _run(steps, "shakeout-github", [str(harbor), "shakeout", "--split", str(work / "shakeout"), "--github", "--out", str(out / "s.md")], cwd=cwd, env=env, markdown_path=out / "s.md")
    _run(steps, "sim-check", [str(harbor), "sim", "check"], cwd=cwd, env=env, timeout=_SIM_TIMEOUT_S)


def _verify(steps: list[dict[str, Any]]) -> int:
    repo = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(prefix="harbor-audit-standalone-") as temporary:
        work = Path(temporary)
        cwd = work / "run"
        cwd.mkdir()
        env = _environment(work)
        try:
            count = _build_wheel(repo, work / _WHEEL_NAME)
        except (AssertionError, OSError, ValueError, zipfile.BadZipFile) as exc:
            _failure(steps, "wheel-build", str(exc) or type(exc).__name__)
            return _finish(steps)
        _success(steps, "wheel-build")
        assert count > 2
        python = work / "venv" / "bin" / "python"
        harbor = work / "venv" / "bin" / "harbor-audit"
        if not _run(steps, "venv-create", [sys.executable, "-m", "venv", str(work / "venv")], cwd=cwd, env=env):
            return _finish(steps)
        install = [str(python), "-m", "pip", "install", "--no-deps", "--no-index", str(work / _WHEEL_NAME)]
        if not _run(steps, "wheel-install", install, cwd=cwd, env=env):
            return _finish(steps)
        if not _run(steps, "distributions", [str(python), "-c", _DISTRIBUTION_CHECK], cwd=cwd, env=env):
            return _finish(steps)
        if not _run(steps, "fixtures", [str(python), "-c", _FIXTURE_SCRIPT], cwd=cwd, env=env):
            return _finish(steps)
        for leak in _LEAKS:
            _write_leaky_task(work / "leaky" / leak, leak)
        _write_strict_task(work / "strict-task")
        _run_cli_steps(steps, harbor, work, cwd, env)
    return _finish(steps)


def main() -> int:
    steps: list[dict[str, Any]] = []
    try:
        return _verify(steps)
    except (AssertionError, OSError, UnicodeError, ValueError) as exc:
        _failure(steps, "workspace", str(exc) or type(exc).__name__)
        return _finish(steps)


if __name__ == "__main__":
    raise SystemExit(main())
