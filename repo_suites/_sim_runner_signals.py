from __future__ import annotations

import contextlib
import io
import json
import random
import signal
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

from . import builder, harness

if TYPE_CHECKING:
    from . import docker_smoke, runner

SEED = 26121801
SIGNALS = (signal.SIGINT, signal.SIGTERM)
CLEANUP = ("rm", "down", "image-rm", "ps", "network", "volume", "image-ls")
STAGES = ("prepare", "build", "up", "seat", "snapshot", "collect", "copy", "grade-build", "grade-run",
          "grade-cp", "grade-exec", "grade-finish", *CLEANUP)


def _handlers() -> dict[signal.Signals, Any]:
    return {sig: signal.getsignal(sig) for sig in SIGNALS}


class _Run:
    def __init__(self, root: Path, fault: str, sig: signal.Signals, nonce: int) -> None:
        self.fault, self.sig, self.nonce = fault, sig, nonce
        self.label = f"{fault}-{sig.name.lower()}"
        self.output = root / self.label
        self.trace: list[str] = []
        self.previous = _handlers()
        self.sent = False
        self.clock = 0
        self.live = False

    def send(self, sig: signal.Signals) -> None:
        handler = signal.getsignal(sig)
        assert callable(handler) and handler is not self.previous[sig]
        cast(Callable[[int, None], None], handler)(sig, None)
        self.sent = True
        assert self.trial.stopping

    def step(self, stage: str) -> None:
        assert len(self.trace) < 50 and stage in (*STAGES, "recover", "logs")
        if self.sent:
            assert stage in (*CLEANUP, "recover"), (SEED, self.fault, self.trace, stage)
        self.clock += 1
        self.trace.append(stage)
        if stage == self.fault and not self.sent:
            self.send(self.sig)
        elif stage == "down" and self.sent:
            self.send(signal.SIGTERM if self.sig == signal.SIGINT else signal.SIGINT)
        if self.fault == "start-error" and stage == "up":
            raise RuntimeError("partial startup")

    def prepare(self, trial: docker_smoke.Trial) -> None:
        self.trial = trial
        heartbeat = json.loads((self.output / "heartbeat.json").read_bytes())
        assert heartbeat["run_id"] == trial.project
        self.prepare_files(trial)
        self.step("prepare")

    def seat(self, run: runner._Run) -> None:
        from . import runner

        if self.fault != "seat":
            self.step("seat")
            return
        killed: list[tuple[int, int]] = []

        def wait(*, timeout: float) -> int:
            if killed:
                assert timeout == 5
                return -signal.SIGKILL
            assert 0 < timeout <= 0.1
            self.step("seat")
            raise subprocess.TimeoutExpired("seat", timeout)

        worker = SimpleNamespace(pid=123, wait=wait)
        processes = SimpleNamespace(DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired,
                                    Popen=lambda *args, **kwargs: worker)
        signals = SimpleNamespace(killpg=lambda pid, sig: killed.append((pid, sig)))
        with patch.object(runner, "subprocess", processes), patch.object(runner, "os", signals):
            rc, expired = runner._spawn(run, ["seat"], self.output, self.output / "out", self.output / "err", 10)
        assert run.trial.stopping and run.cancelled and not expired and rc == -signal.SIGKILL
        assert killed == [(worker.pid, signal.SIGKILL)]

    def command(self, argv: Sequence[str], *, timeout: float, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "docker" and timeout > 0
        if argv[1] == "compose":
            stage = self.compose(argv, timeout)
        elif argv[1] == "exec":
            stage = "grade-finish" if "test-stdout.txt" in argv[-1] else "grade-exec"
            if stage == "grade-finish":
                verifier = self.trial.host / "verifier"
                (verifier / "reward.json").write_text('{"reward": 1.0}', encoding="utf-8")
                (verifier / "details.json").write_text('{"failures": []}', encoding="utf-8")
        elif argv[1] == "image":
            stage = "image-" + argv[2]
        elif argv[1] in {"build", "run", "cp"}:
            stage = "grade-" + argv[1]
        else:
            stage = argv[1]
        if self.sent:
            assert timeout <= (15 if stage in CLEANUP[:3] else 5), (stage, timeout)
        self.step(stage)
        if stage == "image-rm" and self.fault == "down":
            raise RuntimeError("cleanup timeout")
        assert kwargs.get("check", True) or stage in (*CLEANUP, "logs")
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    def compose(self, argv: Sequence[str], timeout: float) -> str:
        assert argv[3] == self.trial.project
        stage = next(s for s in argv if s in {"build", "up", "logs", "exec", "cp", "down"})
        if stage == "up":
            self.live = True
        if stage == "down":
            self.live = False
        if stage == "exec":
            return "collect"
        if stage == "cp":
            path = Path(argv[-1])
            assert path.is_relative_to(self.trial.host)
            path.write_bytes(b"evidence\n")
            return "recover" if timeout <= 5 and self.sent else "copy"
        return stage

    def check(self, rc: int, printed: str) -> None:
        assert _handlers() == self.previous and not self.live, (SEED, self.fault, self.trace)
        assert self.trace[-len(CLEANUP):] == list(CLEANUP), (self.fault, self.trace)
        saved = (self.output / "summary.json").read_text(encoding="utf-8")
        assert saved == printed
        result = json.loads(saved)
        assert self.sent == (self.fault in STAGES), (SEED, self.fault, self.trace)
        if self.sent:
            assert rc == 128 + self.sig and result["error"].split(";")[0] == self.sig.name
            assert result["reward"] is None and not (self.output / "reward.json").exists()
            if "grade-finish" in self.trace:
                raw = (self.output / "interrupted-reward.json").read_bytes()
                assert json.loads(raw)["reward"] == 1.0 and result["verifier_sha256"]
            if self.fault == "down":
                assert result["teardown_errors"] == ["cleanup timeout"]
            if "seat" in self.trace or self.fault == "up":
                assert (self.output / "events.jsonl").read_bytes() == b"evidence\n"
        elif self.fault == "start-error":
            assert rc == 1 and result["reward"] is None and "partial startup" in result["error"]
            assert "seat" not in self.trace
        else:
            assert rc == 0 and result["reward"] == 1.0 and result["error"] is None
            assert json.loads((self.output / "reward.json").read_bytes())["reward"] == 1.0

    def play(self, task: str) -> None:
        from . import docker_smoke, runner

        self.prepare_files = docker_smoke._prepare
        args = ["--out-root", str(self.output.parent), "--task", task, "--mode", "solo",
                "--label", self.label, "--seat-model", "example", "--omp-overlay", ""]
        with (
            patch.object(runner, "_scrubbed_env", return_value={}),
            patch.object(runner, "_maybe_ingest") as ingest,
            patch.object(runner, "_run_parallel", side_effect=self.seat),
            patch.object(runner, "_snapshot", side_effect=lambda *_: self.step("snapshot")),
            patch.object(runner.time, "monotonic", side_effect=lambda: float(self.clock)),
            patch.object(runner.time, "time", side_effect=lambda: float(self.clock)),
            patch.object(runner.secrets, "token_hex", return_value=f"{self.nonce:016x}"),
            patch.object(harness, "seat_problems", return_value=[]),
            patch.object(docker_smoke, "_prepare", side_effect=self.prepare),
            patch.object(docker_smoke, "_run", side_effect=self.command),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            rc = runner.main(args)
            assert ingest.call_count == 1
        self.check(rc, stdout.getvalue())


def _registration_failure() -> None:
    from . import docker_smoke

    saved = _handlers()
    install = signal.signal

    def fail_second(sig: int, handler: Any) -> Any:
        if sig == signal.SIGTERM:
            raise OSError("signal registration failed")
        return install(sig, handler)

    with patch.object(signal, "signal", side_effect=fail_second):
        try:
            with docker_smoke._trial_signals(lambda *_: None):
                raise AssertionError("partial signal setup accepted")
        except OSError as error:
            assert str(error) == "signal registration failed"
    assert _handlers() == saved


def run_dst(root: Path) -> None:
    _registration_failure()
    rng = random.Random(SEED)
    task = next(item.name for item in builder.all_contents() if "solo" in item.modes)
    cases = [(stage, sig) for stage in STAGES for sig in SIGNALS]
    cases.extend([("ok", signal.SIGINT), ("start-error", signal.SIGTERM)])
    rng.shuffle(cases)
    for stage, sig in cases:
        _Run(root, stage, sig, rng.getrandbits(64)).play(task)
