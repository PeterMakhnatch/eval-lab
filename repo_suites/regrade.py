from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import selectors
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import _regrade_guest as guest
from . import _timeout_review, replay, replay_prepare
from .rt_common import canon

Selector = Callable[[dict[str, Any], Path], bool]
DOCKER = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}
LIMIT = 16384
EXIT = {"match": 0, "mismatch": 1, "unmeasured": 2}
ENTRY = "import sys;sys.path.insert(0,'/trusted');from repo_suites._regrade_guest import main;"


def _docker(*args: str) -> str:
    return subprocess.run(
        [*DOCKER, *args], env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=10, text=True,
    ).stdout.strip()


def _image(image: str) -> str:
    if not 1 <= len(image) <= 512:
        raise ValueError("invalid image")
    output = _docker("image", "inspect", '--format={{.Id}} {{json (index .Config "Volumes")}}', "--", image)
    digest, volumes = output.split(" ", 1)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or volumes not in ("null", "{}"):
        raise ValueError("invalid image ID or declared writable volumes")
    return digest


def _create(root: Path, image: str, name: str, *, inspect_timeout: bool = False) -> list[str]:
    if any(c in str(root) for c in ',\r\n"'):
        raise ValueError("unsupported mount path")
    mounts = []
    files = guest.UNSCORED if inspect_timeout else guest.FILES
    paths = [("repo_suites", "/trusted/repo_suites"), *((f"trial/{f}", f"/record/{f}") for f in files)]
    for path, dst in paths:
        mounts.extend(["--mount", f"type=bind,source={root / path},target={dst},readonly,bind-recursive=disabled"])
    return [
        "create", "--name", name, "--pull=never", "--network=none", "--no-healthcheck", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--read-only", "--user=65534:65534", "--pids-limit=64", "--cpus=1",
        "--memory=512m", "--memory-swap=512m", "--log-driver=none", "--ulimit=nofile=128:128", "--ulimit=core=0:0",
        "--ulimit=fsize=134217728:134217728", "--tmpfs=/tmp:rw,nodev,nosuid,exec,size=256m,mode=1777", "--shm-size=8m",
        "--workdir=/tmp", "--env=HOME=/tmp", "--env=PYTHONPATH=", "--env=GIT_TERMINAL_PROMPT=0", *mounts,
        "--entrypoint=/usr/local/bin/python3", image, "-I", "-B", "-S", "-X", "pycache_prefix=/tmp/cache", "-c",
        ENTRY + ("main(inspect_timeout=True)" if inspect_timeout else "main()"),
    ]


def _collect(proc: subprocess.Popen[bytes], deadline: float) -> dict[str, Any]:
    assert proc.stdout is not None
    data = bytearray()
    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ)
        for _ in range(LIMIT + 1):
            left = deadline - time.monotonic()
            if left <= 0 or not sel.select(left):
                raise TimeoutError
            chunk = os.read(proc.stdout.fileno(), LIMIT + 1)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > LIMIT:
                raise ValueError("output limit")
    if proc.wait(timeout=max(0, deadline - time.monotonic())):
        raise ValueError("container failed")
    result = json.loads(data)
    if not isinstance(result, dict) or not isinstance(result.get("reason"), str):
        raise ValueError("invalid sandbox report")
    return result


def _start(container: str, timeout: int) -> dict[str, Any]:
    cmd = [*DOCKER, "start", "--attach", container]
    with subprocess.Popen(cmd, env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            return _collect(proc, time.monotonic() + timeout)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=4)


def _run(root: Path, image: str, timeout: int, *, inspect_timeout: bool = False) -> dict[str, Any]:
    name = "rs-regrade-" + secrets.token_hex(12)
    try:
        container = _docker(*_create(root, image, name, inspect_timeout=inspect_timeout))
    except subprocess.TimeoutExpired:
        _docker("rm", "-f", name)
        raise
    try:
        if not re.fullmatch("[0-9a-f]{64}", container):
            raise ValueError("invalid container ID")
        return _start(container, timeout)
    finally:
        _docker("rm", "-f", name)


def _accept(report: dict[str, Any], result: dict[str, Any]) -> None:
    reason = result["reason"]
    report["reason"] = reason[:80]
    if reason != "graded":
        if isinstance(result.get("error_type"), str):
            report["error_type"] = result["error_type"][:80]
        return
    if any(report[k] != result.get(k) for k in ("files_sha256", "source_sha256", "stored_reward")):
        report["reason"] = "sandbox_input_mismatch"
        return
    if report.get("inspection") == "timeout":
        _timeout_review.accept(report, result)
        return
    reward = replay._reward_value(result.get("replayed_reward"))
    if reward is None or replay._reward_value(result.get("stored_reward")) is None:
        report["reason"] = "invalid_sandbox_reward"
        return
    report.update({key: result[key] for key in ("runtime", "checks", "failures")})
    if "gates" in report:
        report["gates"] = result.get("gates")
    report.update(replayed_reward=reward, status="graded", reason="graded")


def _regrade(
    report: dict[str, Any], root: Path, run: Path, image: str, timeout: int, select: Selector | None,
) -> None:
    trial, package = root / "trial", root / "repo_suites"
    provenance = replay_prepare.prepare(run, trial)
    keys = ("task", "mode", "orchestration_mode", "base", "config_sha256", "event_head",
            "current_verifier_sha256", "historical_verifier_sha256")
    report.update({key: provenance[key] for key in keys})
    report.update(stored_reward=provenance["recorded_reward"], summary_sha256=provenance["source_sha256"]["summary.json"])
    files = {**provenance["source_sha256"], "task.json": provenance["task_sha256"]}
    report["files_sha256"] = {key: files[key] for key in guest.FILES if key in files}
    inspect_timeout = report.get("inspection") == "timeout"
    if inspect_timeout:
        if select is not None or not _timeout_review.prepare(report, provenance, trial):
            return
    elif report["stored_reward"] is None:
        report["reason"] = "missing_recorded_reward"
        return
    if select is not None and not select(report, trial):
        return
    report["reason"] = "invalid_grader_source"
    package.mkdir()
    package.chmod(0o755)
    report["source_sha256"] = guest.source_digest(Path(__file__).parent, package)
    for filename in report["files_sha256"]:
        (trial / filename).chmod(0o444)
    report["reason"] = "local_image_unavailable_or_unsupported"
    report["image"] = _image(image)
    report["reason"] = "sandbox_failed"
    if inspect_timeout:
        _accept(report, _run(root, report["image"], timeout, inspect_timeout=True))
    else:
        _accept(report, _run(root, report["image"], timeout))


def _evaluate(run: Path, image: str, timeout: int, select: Selector | None,
              *, inspect_timeout: bool = False) -> dict[str, Any]:
    if not 1 <= timeout <= 300:
        raise ValueError("timeout must be in 1..300 seconds")
    report: dict[str, Any] = {"schema": 1, "trial": run.name, "status": "unmeasured", "reason": "invalid_record",
              "stored_reward": None, "replayed_reward": None, "image": None, "orchestration_mode": None}
    if inspect_timeout:
        report.update(inspection="timeout", ranking_eligible=False, snapshot=None, limitation=_timeout_review.LIMIT)
    try:
        with TemporaryDirectory(prefix="rs-regrade-") as temp:
            _regrade(report, Path(temp), run, image, timeout, select)
    except (TimeoutError, subprocess.TimeoutExpired):
        report.update(reason="timeout", status="unmeasured", replayed_reward=None)
    except (OSError, ValueError, RuntimeError, AssertionError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        report.update(error_type=type(exc).__name__, status="unmeasured", replayed_reward=None)
    return report


def regrade(run: Path, image: str, timeout: int = 90) -> dict[str, Any]:
    report = _evaluate(run, image, timeout, None)
    if report["status"] == "graded":
        match = report["replayed_reward"] == report["stored_reward"]
        report.update(status="match" if match else "mismatch", reason="equal_rewards" if match else "different_rewards")
    return report


def inspect_timeout(run: Path, image: str, timeout: int = 90) -> dict[str, Any]:
    return _evaluate(run, image, timeout, None, inspect_timeout=True)


def add_grade_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--image", required=True, help="trusted local Linux image with /usr/local/bin/python3 and Git, never pulled")
    parser.add_argument("--timeout", type=int, default=90, help="container runtime limit in seconds, 1..300 (default 90)")
    parser.add_argument("--json", action="store_true",
                        help="print scores, checks, base mode and recorded orchestration (null if absent) as JSON")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites regrade",
        description="Check one trusted closed run missing task.json with the installed built-in verifier in offline Docker.",
        epilog="Exit 0 match, 1 mismatch, 2 unmeasured. A match only checks fixed evidence with the current verifier.",
    )
    parser.add_argument("run", type=Path, help="original recorded directory (read only)")
    add_grade_options(parser)
    parser.add_argument("--inspect-timeout", action="store_true",
                        help="inspect submitted code from a closed, unscored timeout. The run stays unmeasured (exit 2)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 300:
        parser.error("--timeout must be in 1..300 seconds")
    if args.inspect_timeout:
        report = inspect_timeout(args.run, args.image, args.timeout)
        print(canon(report) if args.json else _timeout_review.text(report))
        return EXIT["unmeasured"]
    report = regrade(args.run, args.image, args.timeout)
    text = f"{report['status']} ({report['reason']}) stored={report['stored_reward']} replayed={report['replayed_reward']}"
    text += f" base={report.get('mode', 'unknown')} orchestration={report['orchestration_mode'] or 'unknown'}"
    print(canon(report) if args.json else text)
    return EXIT[report["status"]]


def _dst_case(source: Path, fault: str, token: str) -> tuple[list[str], dict[str, Any]]:
    from unittest.mock import patch

    calls: list[str] = []
    image, container = "sha256:" + "c" * 64, "a" * 64
    name = "rs-regrade-" + token
    inputs: dict[str, Any] = {}

    def docker(*args: str) -> str:
        calls.append(args[0])
        if args[0] == "image":
            assert args[1] == "inspect" and args[-2:] == ("--", "pilot:latest")
            return image + (' {"/var":{}}' if fault == "volume" else " null")
        if args[0] == "rm":
            assert args == ("rm", "-f", name)
            return name
        required = {"--pull=never", "--network=none", "--cap-drop=ALL", "--read-only", "--user=65534:65534",
                    "--security-opt=no-new-privileges", "--pids-limit=64", "--cpus=1", "--memory=512m", image, name}
        assert args[0] == "create" and required.issubset(args) and "pilot:latest" not in args
        mounts = [arg for arg in args if arg.startswith("type=bind")]
        assert len(mounts) == 5 and all(",readonly," in arg and "docker.sock" not in arg for arg in mounts)
        paths = [Path(arg.split(",")[1].removeprefix("source=")) for arg in mounts]
        assert all(not path.is_relative_to(source) for path in paths)
        inputs["source_sha256"] = guest.source_digest(paths[0])
        inputs["files_sha256"] = {p.name: guest.replay_checkpoint.file_sha256(p) for p in paths[1:]}
        if fault == "create_timeout":
            raise subprocess.TimeoutExpired("docker create", timeout=10)
        return container

    def start(identifier: str, timeout: int) -> dict[str, Any]:
        calls.append("start")
        assert identifier == container and timeout == 13
        if fault == "timeout":
            raise TimeoutError
        if fault == "changed":
            inputs["source_sha256"] = "f" * 64
        reward = 1.0 if fault == "mismatch" else 0.0
        record = {**inputs, "stored_reward": 0.0, "runtime": ["python", "git"]}
        failures = [] if reward else [fault]
        details = {"reward": reward, "chain_ok": True, "closed": True, "failures": failures, "checks": {}}
        record["reason"] = guest.verify(record, reward, details)
        return record

    with (
        patch.object(secrets, "token_hex", return_value=token),
        patch(__name__ + "._docker", docker),
        patch(__name__ + "._start", start),
    ):
        return calls, regrade(source, "pilot:latest", 13)


def _dst_check_deadlines(root: Path, seed: int) -> None:
    import random
    from unittest.mock import Mock, patch

    from . import rt_check, rt_verify

    rng = random.Random(seed)
    work = root / "candidate"
    work.mkdir()
    commands = [["python3", "-m", "unittest", "discover"], ["check-tool"]]
    for index, argv in enumerate(rng.sample(commands, 2)):
        check = {"name": "unit", "argv": argv, "timeout_sec": rng.randint(10, 20)}
        for phase in rng.sample(("initial", "seat", "repeat"), 3):
            good = Mock(pid=101, returncode=1)
            good.wait.return_value = 1
            slow = Mock(pid=102, returncode=-9)
            slow.wait.side_effect = [subprocess.TimeoutExpired("unit", check["timeout_sec"]), -9]
            calls = [good, slow] if phase == "repeat" else [slow]
            failures: list[str] = []
            with (
                patch.object(rt_check.subprocess, "Popen", side_effect=calls),
                patch.object(rt_check.os, "killpg") as kill,
                patch.object(rt_verify, "_kill_strays", return_value=0) as cleanup,
            ):
                if phase == "initial":
                    assert not rt_verify._run_check(check, work, root, failures=failures)
                else:
                    case = root / f"deadline-{index}-{phase}"
                    assert not rt_verify._grader_only([check], {"unit": True}, work, case, failures)
                assert slow.wait.call_count == 2 and cleanup.call_count == len(calls)
                kill.assert_called_once_with(102, rt_check.signal.SIGKILL)
            assert failures == ["check_timeout"], (seed, phase, argv)
            details = {"failures": failures, "reward": 0.0, "checks": {}, "chain_ok": True, "closed": True}
            assert guest.verify({}, None, details) == "check_timeout"


def run_dst(root: Path) -> None:
    import random

    from . import _sim_timeout_review

    _sim_timeout_review.run_dst(root)
    seed = 26121734
    rng = random.Random(seed)
    source, _ = replay_prepare._dst_source(root, seed)
    _dst_check_deadlines(root, seed)
    before = {key: (source / key).read_bytes() for key in replay_prepare.LIMITS}
    outcomes = {"create_timeout": (2, "timeout"), "check_timeout": (2, "check_timeout"),
                "gates_exception": (2, "verifier_error"),
                "match": (0, "equal_rewards"), "mismatch": (1, "different_rewards"), "timeout": (2, "timeout"),
                "verifier_exception": (2, "verifier_error"), "changed": (2, "sandbox_input_mismatch"),
                "base_mismatch": (2, "evidence_mismatch"), "volume": (2, "local_image_unavailable_or_unsupported")}
    for fault, (code, reason) in rng.sample(list(outcomes.items()), len(outcomes)):
        calls, report = _dst_case(source, fault, rng.randbytes(12).hex())
        expected = {"volume": ["image"], "create_timeout": ["image", "create", "rm"]}
        assert calls == expected.get(fault, ["image", "create", "start", "rm"]), (seed, fault)
        assert EXIT[report["status"]] == code and report["reason"] == reason, (seed, fault, report)
        assert report["stored_reward"] == 0.0 and report["replayed_reward"] == (None if code == 2 else float(code))
        assert all((source / key).read_bytes() == data for key, data in before.items())
        assert report["orchestration_mode"] is None
    summary = json.loads(before["summary.json"])
    for label in rng.sample(("team-falsify", "falsify-loop"), 2):
        (source / "summary.json").write_text(canon({**summary, "orchestration_mode": label}), encoding="utf-8")
        calls, report = _dst_case(source, "match", rng.randbytes(12).hex())
        if label == "team-falsify":
            assert calls and report["mode"] == "team" and report["orchestration_mode"] == label
        else:
            assert not calls and report["reason"] == "invalid_record" and report["orchestration_mode"] is None
    (source / "summary.json").write_bytes(before["summary.json"])
    (source / "reward.json").unlink()
    for reason in ("invalid_record", "missing_recorded_reward"):
        calls, report = _dst_case(source, "forbidden", rng.randbytes(12).hex())
        assert not calls and report["status"] == "unmeasured" and report["reason"] == reason
        summary = json.loads(before["summary.json"])
        (source / "summary.json").write_text(canon({**summary, "reward": None}), encoding="utf-8")
