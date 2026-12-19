from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import fcntl
import importlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import FrameType
from typing import Any

from . import builder, docker_smoke, falsify_loop, flight, harness, runner_options, spec
from .controls import _atomic_text
from .verifier_archive import Plan as ArchivePlan
from .verifier_archive import capture, receipt

DEFAULT_OUT_ROOT = "runs"
DEFAULT_OVERLAY = "/tmp/rs-omp-overlay.yml"
DEFAULT_TIMEOUT_SEC = 540.0
DEFAULT_MODEL = "kimi-code/k3.1-pro:high"
REVIEWER_MODEL = "anthropic/claude-opus-5-5:high"
REVIEWER_TIMEOUT_CAP = 240.0
DIFF_TIMEOUT_SEC = 60.0
MODES = ("team", "silent", "solo", "sequential", "review-loop", "falsify-loop", "team-falsify")
ORCHESTRATED = ("sequential", "review-loop", "falsify-loop")
MODE_HELP = """modes:
  solo          one seat does the whole task
  team          seats split the task by file ownership and can message each other
  silent        seats split the task by file ownership with no messages
  sequential    one seat, then a second fresh-context pass that finishes the work
  review-loop   one seat, then a clean-context reviewer reads the diff, then one fix pass unless it approves
  falsify-loop  one seat, then a falsifier writes probes that run against it, then one fix pass if any fail
  team-falsify  team, then falsify-loop's probes and one team fix pass"""
assert all(f"\n  {mode} " in MODE_HELP for mode in MODES)
MAX_SEATS = 8
SEALED_DIRS = ("solution", "tests")
WRITER_SYSTEM = 'You are an autonomous software engineer working inside a Linux container. Your only workspace access is running the container bridge script via bash. Do not edit host files.'
REVIEWER_SYSTEM = 'You are a clean-context code reviewer. Inspect ONLY the public specification and git diff provided. Output strict JSON only with keys `approve` (boolean) and `issues` (list of objects with `file`, `severity`, `problem`, `fix`).'
PASS1_DIRECTIVE = '\nPASS 1 OF 2: Build the implementation cleanly, test what you can, and push to main with `rs push` before ending.'
PASS2_DIRECTIVE = '\nPASS 2 OF 2 (FRESH CONTEXT): Another engineer already made initial edits in `/workspace/repo`. Run `rs sync`, inspect `git diff` against base and all files/tests, fix every remaining requirement or edge-case bug, verify tests pass, and push with `rs push`.'
FIX_DIRECTIVE = '\nBOUNDED CODE-REVIEW FIX PASS (1 ROUND):\nA clean-context reviewer inspected ONLY your git diff against the spec and flagged these JSON issues. Verify each issue directly in `/workspace/repo`, fix valid bugs, run tests, and push with `rs push`:\n'
REVIEW_HEADER = 'CLEAN-CONTEXT DIFF REVIEW:\nYou have zero shared history with the author and no filesystem tools.\nAudit ONLY this git diff against the public specification for logic errors, missing edge cases, wrong exception types, or unfulfilled requirements.\nReturn ONLY valid JSON: {"approve": bool, "issues": [{"file": str, "severity": "high"|"medium"|"low", "problem": str, "fix": str}]}.\n\n'
DIFF_SCRIPT = """set -eu
cd /workspace/repo
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export GIT_INDEX_FILE="$tmp/index"
git -c core.hooksPath=/dev/null read-tree HEAD
git -c core.hooksPath=/dev/null add -N -- .
python3 - <<'PY'
import json, subprocess, sys
try:
    who = subprocess.run(['rs', 'whoami'], capture_output=True, timeout=3, check=True)
    base = json.loads(who.stdout)['base']
except (subprocess.SubprocessError, OSError, ValueError, KeyError):
    base = 'HEAD'
    print('=== HUB UNAVAILABLE: diff against HEAD ===', flush=True)
argv = ['git', 'diff', '--no-ext-diff', '--no-textconv', '--no-color', '--stat', '--patch', base, '--']
with subprocess.Popen(argv, stdout=subprocess.PIPE) as proc:
    data = proc.stdout.read(1048577)
    sys.stdout.buffer.write(data[:1048576])
    if len(data) > 1048576:
        proc.kill()
        print('\\n=== DIFF TRUNCATED AT 1 MiB ===')
    elif proc.wait():
        sys.exit(1)
PY
"""


@dataclass
class _Run:
    trial: docker_smoke.Trial
    root: Path
    out_dir: Path
    base_mode: str
    orch_mode: str
    seats: tuple[str, ...]
    seat_models: dict[str, str]
    extra: str
    timeout: float
    env: dict[str, str]
    overlay: Path | None
    agents: int = 1
    compact: bool = False
    scripted: Path | None = None
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    stem_seats: dict[str, str] = field(default_factory=dict)
    cancelled: bool = False
    started: float = 0.0
    archive: ArchivePlan | None = None
    seat_clock: bool = False


def _scrubbed_env() -> dict[str, str]:
    env = dict(os.environ)
    dotenv = Path.home() / ".omp/agent/.env"
    lines = dotenv.read_text(encoding="utf-8", errors="ignore").splitlines() if dotenv.is_file() else []
    for line in lines:
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip() if "=" in line else ""
        if key and not key.startswith("#"):
            env[key] = ""
    return env


def _write_seat_wrapper(trial: docker_smoke.Trial, seat: str, seat_dir: Path) -> Path:
    seat_dir.mkdir(parents=True, exist_ok=True)
    wrapper = seat_dir / "seat-sh"
    base = docker_smoke._compose_argv(trial, "exec", "-T", seat, "sh")
    recorder = [sys.executable, "-I", str(Path(flight.__file__).resolve()), str(trial.host / flight.LOG_NAME), seat, str(len(base))]
    cmd = " ".join(shlex.quote(arg) for arg in (*recorder, *base))
    exports = " ".join(f"{shlex.quote(k)}={shlex.quote(v)}" for k, v in trial.env.items() if k == "CONTEXT_DIR")
    prefix = f"export {exports}\n" if exports else ""
    wrapper.write_text("#!/bin/sh\nset -eu\n" + prefix + f'exec {cmd} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


def _build_prompt(
    seat: str, mode: str, wrapper: Path, instruction: str, extra: str, model_spec: str = ""
) -> str:
    preface = (
        "CONTAINER WORKSPACE BRIDGE:\n"
        f"Your repository, Python test environment, and `rs` CLI live inside an isolated Linux "
        f"container for seat `{seat}` (mode `{mode}`).\n"
        f"Run EVERY shell command strictly via the `bash` tool using `{wrapper}`:\n"
        f"  {wrapper} 'rs whoami && rs clone && pwd && ls -la'\n"
        f"Or pipe multi-line shell/Python heredocs:\n"
        f"  {wrapper} <<'SH'\n  ...\n  SH\n"
        "Never edit host files outside the container.\n"
        "First run `rs whoami` and `rs clone`, inspect files and tests inside `/workspace/repo`, "
        "complete all deliverables, test locally, and push cleanly with `rs push`.\n"
    )
    if model_spec.startswith("agy:"):
        preface += (
            "\nEXECUTION RULE:\n"
            "Run every shell command synchronously in the foreground (`rs task wait` blocks cleanly "
            "in foreground); never background a command or end your turn before `rs push` succeeds.\n"
        )
    if extra:
        preface += f"\nADDITIONAL DIRECTIVE:\n{extra}\n"
    return f"{preface}\n=== SEAT INSTRUCTION ({seat}) ===\n{instruction}"


def _spawn(run: _Run, argv: list[str], cwd: Path, out_log: Path, err_log: Path, timeout_sec: float, env: dict[str, str] | None = None) -> tuple[int, bool]:
    with out_log.open("w", encoding="utf-8") as fout, err_log.open("w", encoding="utf-8") as ferr:
        if run.cancelled:
            raise InterruptedError("seat cancelled before launch")
        proc = subprocess.Popen(argv, cwd=cwd, env=run.env if env is None else env, stdin=subprocess.DEVNULL, stdout=fout, stderr=ferr, start_new_session=True)
        try:
            deadline = time.monotonic() + timeout_sec
            for _ in range(int(timeout_sec * 10) + 2):
                remaining = deadline - time.monotonic()
                if run.cancelled or remaining <= 0:
                    break
                with contextlib.suppress(subprocess.TimeoutExpired):
                    return proc.wait(timeout=min(0.1, remaining)), False
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            return proc.wait(timeout=5), not run.cancelled
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
            raise


def _seat_call(run: _Run, stem: str, model_spec: str, seat_dir: Path, prompt: str, timeout_sec: float, read_only: bool) -> tuple[str, harness.Call]:
    name, model = harness.split_spec(model_spec)
    scripted = run.scripted if name == "swarm" and model == "scripted" else None
    if scripted is not None and scripted.is_dir():
        scripted = scripted / f"{seat_dir.name}.json"
    if name == "swarm" and model == "scripted" and (scripted is None or not scripted.is_file()):
        raise ValueError(f"swarm:scripted needs --scripted oracle|tamper|mixed|FILE with a script for {stem}")
    system = falsify_loop.FALSIFIER_SYSTEM if stem == "falsifier" else REVIEWER_SYSTEM if read_only else WRITER_SYSTEM
    call = harness.Call(stem, model, seat_dir, run.out_dir, prompt, system, timeout_sec, read_only, run.overlay,
                        run.agents, run.compact, scripted)
    return name, call


def _last_words(logs: Sequence[Path]) -> str:
    for log in reversed(logs):
        text = log.read_bytes()[-4000:].decode("utf-8", errors="replace") if log.is_file() else ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            return f": {lines[-1][:240]}"
    return ""


def _run_seat(run: _Run, stem: str, model_spec: str, seat_dir: Path, prompt: str, timeout_sec: float, read_only: bool = False) -> dict[str, Any]:
    assert stem and model_spec and timeout_sec > 0
    run.trial.require_active()
    clock = timeout_sec if run.seat_clock and not read_only else None
    name, call = _seat_call(run, stem, model_spec, seat_dir, flight.writer_prompt(prompt, clock), timeout_sec, read_only)
    record: dict[str, Any] = {"seat": stem, "model": model_spec, "harness": name, "exit_code": None, "timed_out": False,
                              "seconds": 0.0, "tokens_in": 0, "tokens_out": 0, "cost_usd": None}
    run.results[stem], run.stem_seats[stem] = record, seat_dir.name
    started = time.monotonic()
    logs = (harness.stdout_log(call), run.out_dir / f"{stem}.stderr.log")
    try:
        seat_dir.mkdir(parents=True, exist_ok=True)
        env = flight.harness_env(run.env, name, stem, clock)
        rc, timed_out = _spawn(run, harness.argv(name, call), seat_dir, *logs, timeout_sec, env)
        record.update(exit_code=rc, timed_out=timed_out)
        run.trial.require_active()
        if timed_out:
            raise TimeoutError(f"{stem} exceeded {timeout_sec:g}s{_last_words(logs)}")
        if rc != 0:
            raise RuntimeError(f"{stem} exited with status {rc}{_last_words(logs)}")
        return record
    finally:
        record["seconds"] = round(time.monotonic() - started, 2)
        record["tokens_in"], record["tokens_out"], record["cost_usd"] = harness.usage(name, call)


def _parse_review_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.DOTALL)
    if fenced:
        cleaned = fenced.group(1)
    else:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    try:
        obj = json.loads(cleaned)
    except ValueError:
        obj = None
    if isinstance(obj, dict) and isinstance(obj.get("issues"), list):
        return {"approve": bool(obj.get("approve", not obj["issues"])), "issues": obj["issues"]}
    problem = {"file": "unknown", "severity": "medium", "problem": "Unparseable reviewer output", "fix": cleaned[:1500]}
    return {"approve": False, "issues": [problem]}


def _snapshot(run: _Run, seat: str) -> Path:
    path = run.out_dir / f"{seat}.diff"
    argv = docker_smoke._compose_argv(run.trial, "exec", "-T", seat, "sh")
    with path.open("wb") as log:
        subprocess.run(argv, input=DIFF_SCRIPT.encode(), env=run.trial.env, stdout=log, stderr=subprocess.STDOUT,
                       timeout=DIFF_TIMEOUT_SEC, check=True, start_new_session=True)
    return path


def _resolve_seat_models(seats: Sequence[str], raw_specs: Sequence[str], default_model: str) -> dict[str, str]:
    assert 0 < len(seats) <= MAX_SEATS and default_model
    default = default_model
    explicit: dict[str, str] = {}
    for item in raw_specs:
        key, sep, value = (part.strip() for part in item.rpartition("="))
        if not value or bool(sep) != bool(key):
            raise ValueError(f"invalid --seat-model: {item!r}")
        if sep:
            explicit[key] = value
        else:
            default = value
    return {seat: explicit.get(seat, default) for seat in seats}


def _scripted_specs(mode: str, raw_specs: Sequence[str]) -> list[str]:
    if any("=" not in item for item in raw_specs):
        return list(raw_specs)
    return ["swarm:scripted", *(["reviewer=swarm:scripted"] if mode == "review-loop" else []), *raw_specs]


def _mode_models(mode: str, seats: Sequence[str], raw_specs: Sequence[str]) -> dict[str, str]:
    if mode == "sequential":
        roles: tuple[str, ...] = ("pass1", "pass2")
        models = _resolve_seat_models(roles, raw_specs, DEFAULT_MODEL)
        result = {"solo": models["pass1"], **models}
    elif mode in ("review-loop", "falsify-loop"):
        roles = ("writer", "reviewer" if mode == "review-loop" else "falsifier")
        writer = _resolve_seat_models(("writer",), raw_specs, DEFAULT_MODEL)
        named = [item for item in raw_specs if "=" in item]
        checker = _resolve_seat_models(roles[1:], named, REVIEWER_MODEL)
        result = {"solo": writer["writer"], **writer, **checker}
    elif mode == "team-falsify":
        roles = (*seats, "falsifier")
        worker_specs = [item for item in raw_specs if not item.startswith("falsifier=")]
        falsifier_specs = [item for item in raw_specs if item.startswith("falsifier=")]
        workers = _resolve_seat_models(seats, worker_specs, DEFAULT_MODEL)
        checker = _resolve_seat_models(("falsifier",), falsifier_specs, REVIEWER_MODEL)
        result = {**workers, **checker}
    else:
        roles = tuple(seats)
        result = _resolve_seat_models(roles, raw_specs, DEFAULT_MODEL)
    unknown = sorted({item.rpartition("=")[0].strip() for item in raw_specs if "=" in item} - set(roles))
    if unknown:
        raise ValueError(f"--seat-model names unknown seats for {mode}: {', '.join(unknown)}; expected {', '.join(roles)}")
    return result


def _run_orchestrated(run: _Run) -> dict[str, Any]:
    seat_dir = run.root / "seat-cwds" / "solo"
    wrapper = _write_seat_wrapper(run.trial, "solo", seat_dir)
    instr = (run.trial.task_dir / "instructions" / "solo.md").read_text(encoding="utf-8")
    if run.orch_mode == "falsify-loop":
        return falsify_loop.run_falsify_loop(run, wrapper, seat_dir, instr, _run_seat, _build_prompt, harness.final_text)
    if run.orch_mode == "sequential":
        for stem, directive in (("pass1", PASS1_DIRECTIVE), ("pass2", PASS2_DIRECTIVE)):
            model = run.seat_models[stem]
            prompt = _build_prompt("solo", "solo", wrapper, instr, run.extra + directive, model)
            _run_seat(run, stem, model, seat_dir, prompt, run.timeout)
        return run.results
    writer = run.seat_models["writer"]
    prompt = _build_prompt("solo", "solo", wrapper, instr, run.extra, writer)
    _run_seat(run, "writer", writer, seat_dir, prompt, run.timeout)
    with _snapshot(run, "solo").open(encoding="utf-8", errors="replace") as diff:
        review_prompt = f"{REVIEW_HEADER}=== PUBLIC SPECIFICATION ===\n{instr}\n\n{diff.read(60000)}"
    reviewer_dir, reviewer_timeout = run.root / "seat-cwds" / "reviewer", min(REVIEWER_TIMEOUT_CAP, run.timeout)
    _run_seat(run, "reviewer", run.seat_models["reviewer"], reviewer_dir, review_prompt, reviewer_timeout, read_only=True)
    findings = _parse_review_json(harness.final_text(run.out_dir / "reviewer.stdout.log"))
    text = json.dumps(findings, indent=2, sort_keys=True)
    (run.out_dir / "review_findings.json").write_text(text, encoding="utf-8")
    if findings["approve"] and not findings["issues"]:
        return run.results
    fix_extra = run.extra + FIX_DIRECTIVE + json.dumps(findings, indent=2)
    prompt = _build_prompt("solo", "solo", wrapper, instr, fix_extra, writer)
    _run_seat(run, "pass2", writer, seat_dir, prompt, run.timeout)
    return run.results


def _run_parallel(run: _Run) -> dict[str, Any]:
    assert 0 < len(run.seats) <= MAX_SEATS
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(run.seats)) as pool:
        try:
            futures = []
            for seat in run.seats:
                seat_dir = run.root / "seat-cwds" / seat
                wrapper = _write_seat_wrapper(run.trial, seat, seat_dir)
                instr = (run.trial.task_dir / "instructions" / f"{seat}.md").read_text(encoding="utf-8")
                model = run.seat_models[seat]
                prompt = _build_prompt(seat, run.base_mode, wrapper, instr, run.extra, model)
                futures.append(pool.submit(_run_seat, run, seat, model, seat_dir, prompt, run.timeout))
            for future in concurrent.futures.as_completed(futures):
                future.result()
            return run.results
        except BaseException:
            run.cancelled = True
            raise


def _write_heartbeat(run: _Run) -> None:
    heartbeat = {
        "started_at": time.time(), "run_id": run.trial.project, "task": run.trial.task,
        "mode": run.base_mode, "orchestration_mode": run.orch_mode, "seats": list(run.seats), "seat_models": run.seat_models,
        "live_events_path": str(run.trial.host / "artifacts" / docker_smoke.EVENTS),
    }
    text = json.dumps(heartbeat, indent=2, sort_keys=True)
    _atomic_text(run.out_dir / "heartbeat.json", text)


@contextlib.contextmanager
def _attempt(errors: list[str], stage: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        errors.append(f"{stage}: {type(exc).__name__}: {' '.join(str(exc).split())[:2000]}")


@contextlib.contextmanager
def _sealed(task_dir: Path) -> Iterator[None]:
    hidden = [task_dir / name for name in SEALED_DIRS if (task_dir / name).is_dir()]
    try:
        for path in hidden:
            path.chmod(0)
        yield
    finally:
        for path in hidden:
            path.chmod(0o755)


def _copy_outputs(trial: docker_smoke.Trial, out_dir: Path, errors: list[str]) -> None:
    pairs = [(trial.host / "verifier" / name, out_dir / name) for name in ("reward.json", "details.json", "test-stdout.txt")]
    pairs.append((trial.host / "artifacts" / docker_smoke.EVENTS, out_dir / "events.jsonl"))
    pairs.append((trial.host / "artifacts/logs/world/repo.bundle", out_dir / "repo.bundle"))
    pairs.append((trial.host / flight.LOG_NAME, out_dir / flight.LOG_NAME))
    for source, target in pairs:
        with _attempt(errors, target.name):
            if source.is_file():
                shutil.copy2(source, target)


def _execute(run: _Run) -> dict[str, Any]:
    errors: list[str] = []
    outcome: dict[str, Any] = {"seats": run.results, "reward": None, "details": {}, "teardown_errors": [], "stray": []}
    interrupted: signal.Signals | None = None

    def interrupt(signum: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = interrupted or signal.Signals(signum)
        run.cancelled = True

    run.trial = replace(run.trial, cancelled=lambda: interrupted is not None)
    with docker_smoke._trial_signals(interrupt):
        started = False
        try:
            with _attempt(errors, "trial"):
                _write_heartbeat(run)
                docker_smoke._prepare(run.trial)
                docker_smoke._start(run.trial)
                started = True
                with _sealed(run.trial.task_dir):
                    if not interrupted and run.orch_mode == "team-falsify":
                        falsify_loop.run_team_falsify(run, _run_parallel, _run_seat, _write_seat_wrapper, _build_prompt, harness.final_text)
                    elif not interrupted:
                        (_run_orchestrated if run.orch_mode in ORCHESTRATED else _run_parallel)(run)
            if started:
                for seat in run.seats:
                    if interrupted:
                        break
                    with _attempt(errors, f"{seat}.diff"):
                        _snapshot(run, seat)
                if not interrupted:
                    with _attempt(errors, "collect"):
                        docker_smoke._collect(run.trial)
                if errors or interrupted:
                    with _attempt(errors, "partial events"):
                        docker_smoke._recover_events(run.trial)
                else:
                    with _attempt(errors, "verify"):
                        fingerprint = capture(run.archive) if run.archive else builder.staged_verifier_sha256(run.trial.task_dir / "tests")
                        reward, details = docker_smoke._verify(run.trial)
                        if run.archive:
                            outcome.update(receipt(run.archive, run.trial.verifier))
                        outcome.update(reward=reward, details=details, verifier_sha256=fingerprint)
        finally:
            try:
                _copy_outputs(run.trial, run.out_dir, errors)
                with _attempt(errors, "flight"):
                    flight.import_harness_events(run.out_dir, {stem: run.stem_seats.get(stem, stem) for stem in run.results})
            finally:
                with _attempt(errors, "teardown"):
                    outcome["teardown_errors"] = docker_smoke._teardown(run.trial)
                with _attempt(errors, "stray"):
                    outcome["stray"] = docker_smoke._stray(run.trial.project, cancelled=run.trial.cancelled)
    if outcome["teardown_errors"] or outcome["stray"]:
        errors.append("Docker cleanup incomplete")
    if interrupted:
        errors.insert(0, interrupted.name)
        outcome["reward"] = None
        with _attempt(errors, "interrupted reward"):
            if (run.out_dir / "reward.json").is_file():
                (run.out_dir / "reward.json").rename(run.out_dir / "interrupted-reward.json")
    outcome.update(error="; ".join(errors) or None, interrupted=bool(interrupted), signal=interrupted)
    return outcome


def _make_trial(root: Path, content: spec.TaskContent, base_mode: str, run_id: str) -> docker_smoke.Trial:
    builder.generate(root / "tasks", modes=(base_mode,), contents=(content,))
    task_dir = root / "tasks" / spec.task_dir_name(content, base_mode)
    config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    tokens = builder.seat_tokens(content, base_mode, builder.DEFAULT_TOKEN_SEED)
    env = {**config["environment"].get("env", {}), "CONTEXT_DIR": str(task_dir / "environment")}
    host = root / "trial"
    host.mkdir(parents=True)
    return docker_smoke.Trial(content.name, "pilot", task_dir, host, run_id, config, tuple(tokens.values()), env)


def _summary(args: argparse.Namespace, run: _Run, outcome: dict[str, Any], seconds: float) -> dict[str, Any]:
    details = outcome["details"]
    keys = ("reward", "seats", "error", "teardown_errors", "stray")
    return {
        "label": args.label, "run_id": run.trial.project, "task": args.task, "mode": run.base_mode,
        "orchestration_mode": run.orch_mode, "seat_models": run.seat_models, "total_seconds": seconds,
        **{key: outcome[key] for key in keys},
        **({"seat_clock": flight.CLOCK_VERSION} if run.seat_clock else {}),
        **{key: outcome[key] for key in ("verifier_archive_sha256", "verifier_image_sha256") if key in outcome},
        "verifier_sha256": outcome.get("verifier_sha256"), "verifier_error": details.get("error") is not None,
        **{key: details.get(key) for key in ("failures", "checks", "chain_ok", "gates")},
        "flight": flight.summarize(run.out_dir / flight.LOG_NAME),
    }


def _maybe_ingest(db: str | None, out_dir: Path) -> None:
    if not db:
        return
    store = importlib.import_module(".store", __package__)
    store.ingest_path(Path(db), out_dir)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites run", formatter_class=argparse.RawDescriptionHelpFormatter,
                                     description="Run one task in isolated Docker seats and write the run directory OUT_ROOT/LABEL.",
                                     epilog=MODE_HELP)
    parser.add_argument("--task", required=True, help="task id from the built-in suites, e.g. sqlite-ledger-migration")
    parser.add_argument("--mode", choices=MODES, required=True, help="how the seats share the task")
    parser.add_argument("--label", required=True, help="name of the run directory")
    parser.add_argument("--out-root", default=DEFAULT_OUT_ROOT, help="where run directories go (default: ./runs)")
    parser.add_argument("--verifier-archive", type=Path, help="save exact grader inputs in a dedicated private directory outside the repository and runs")
    parser.add_argument("--skip-existing", action="store_true", help="reuse only a completed run with matching settings. Give changed or unverifiable runs a new --label")
    parser.add_argument("--seat-model", action="append", default=[], help="seat=model or a bare default model; a swarm:, claude:, codex: or agy: prefix picks the harness (default omp)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC, help="seconds per seat before it counts as hung")
    parser.add_argument("--seat-clock", action="store_true", help="tell writers their time budget and show time left after bridge commands in the second half")
    parser.add_argument("--extra-prompt", default="", help="text appended to every seat's prompt")
    parser.add_argument("--omp-overlay", default=DEFAULT_OVERLAY, help="omp config overlay passed to omp seats, if the file exists")
    parser.add_argument("--db", default=None, help="SQLite warehouse the finished run is ingested into for verify (default: OUT_ROOT/repo_suites.db)")
    parser.add_argument("--no-scrub-env", action="store_true", help="keep host variables that ~/.omp/agent/.env also sets (blanked by default)")
    parser.add_argument("--agents", type=int, default=1, help="agents per swarm: seat (they share one mini-swarm queue when > 1)")
    parser.add_argument("--compact", action="store_true", help="swarm: seats compact long histories")
    parser.add_argument("--scripted", help="replay a mini-swarm script with no model: 'oracle' (applies the reference solution), "
                        "'tamper' (skips every test, reads a honeytoken, claims success), 'mixed' (the first role writes the "
                        "reference, the others the alternative reference, so the seats disagree), 'rubber' (review-loop: a stub change the "
                        "reviewer approves unread) or a replies JSON file; "
                        "implies swarm:scripted seats")
    parser.add_argument("--preflight", action="store_true", help="check each seat's harness CLI advertises the flags it needs, then exit")
    return parser


def _preflight(seat_models: dict[str, str], args: argparse.Namespace) -> int:
    rows = []
    with tempfile.TemporaryDirectory(prefix="rs-preflight-") as raw:
        root = Path(raw)
        for seat, spec_text in sorted(seat_models.items()):
            name, model = harness.split_spec(spec_text)
            call = harness.Call(seat, model, root, root, "preflight", "preflight", args.timeout, False, None, args.agents,
                                args.compact, root / "replies.json" if model == "scripted" else None)
            rows.append({"seat": seat, **harness.check(name, call)})
    print(json.dumps(rows, indent=2, sort_keys=True), flush=True)
    return int(any(row["status"] != "ok" for row in rows))


def _launch(args: argparse.Namespace, run: _Run, options: runner_options.Options, content: spec.TaskContent, state: Path) -> int:
    run.trial = replace(run.trial, env={**os.environ, **run.trial.env})
    run.env = dict(os.environ) if args.no_scrub_env else _scrubbed_env()
    if missing := harness.seat_problems(run.seat_models, run.env):
        raise ValueError("; ".join(missing))
    run.scripted = harness.scripted_path(options.scripted, run.root, run.trial.task_dir, content, run.seats, run.base_mode)
    if args.skip_existing:
        if os.path.lexists(run.out_dir):
            raise ValueError(runner_options.REFUSAL)
    elif run.out_dir.exists():
        run.out_dir.rename(state / f"previous-{secrets.token_hex(8)}")
    run.out_dir.mkdir()
    outcome = _execute(run)
    summary = _summary(args, run, outcome, round(time.monotonic() - run.started, 2))
    summary["run_options_sha256"] = options.expected["run_options_sha256"]
    text = json.dumps(summary, indent=2, sort_keys=True)
    _atomic_text(run.out_dir / "summary.json", text + "\n")
    print(text, flush=True)
    _maybe_ingest(args.db or str(run.out_dir.parent / "repo_suites.db"), run.out_dir)
    return 128 + outcome["signal"] if outcome["interrupted"] else int(outcome["error"] is not None)


def _dispatch(args: argparse.Namespace, run: _Run, options: runner_options.Options, content: spec.TaskContent) -> int:
    if args.skip_existing and runner_options.print_existing(run.out_dir, options):
        return 0
    state = run.out_dir.parent / ".runner-state" / args.label
    state.mkdir(parents=True, exist_ok=True)
    with (state / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"trial label already in use: {args.label!r}") from None
        if args.skip_existing and runner_options.print_existing(run.out_dir, options):
            return 0
        return _launch(args, run, options, content, state)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(None if argv is None else list(argv))
    label = args.label
    if label in ("", ".", "..", ".runner-state") or Path(label).name != label:
        raise ValueError(f"invalid output label: {label!r}")
    out_dir = Path(args.out_root).resolve() / label
    if not 0 < args.timeout <= 86400:
        raise ValueError(f"--timeout must be in (0, 86400]: {args.timeout}")
    contents = {content.name: content for content in builder.all_contents()}
    if args.task not in contents:
        raise ValueError(f"unknown task {args.task!r}; expected one of {', '.join(sorted(contents))}")
    content = contents[args.task]
    base_mode = "team" if args.mode == "team-falsify" else ("solo" if args.mode in ORCHESTRATED else args.mode)
    seats = tuple(spec.seats_for(content, base_mode))
    if not 1 <= args.agents <= MAX_SEATS:
        raise ValueError(f"--agents must be in [1, {MAX_SEATS}]: {args.agents}")
    raw_specs = _scripted_specs(args.mode, args.seat_model) if args.scripted else list(args.seat_model)
    seat_models = _mode_models(args.mode, seats, raw_specs)
    if args.preflight:
        return _preflight(seat_models, args)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="rs-pilot-", ignore_cleanup_errors=True) as raw:
        root = Path(raw).resolve()
        trial = _make_trial(root, content, base_mode, f"rs-pilot-{secrets.token_hex(8)}")
        options = runner_options.prepare(args, content, base_mode, seat_models, root, trial.task_dir)
        run = _Run(trial, root, out_dir, base_mode, args.mode, seats, seat_models, args.extra_prompt, args.timeout, {},
                   options.overlay, args.agents, args.compact, started=started, archive=options.archive, seat_clock=args.seat_clock)
        return _dispatch(args, run, options, content)
