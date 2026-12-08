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
import tempfile
import time
import tomllib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any

from . import builder, docker_smoke, falsify_loop, mini_swarm_adapter, spec, trace_audit
from .controls import _atomic_text

DEFAULT_OUT_ROOT = "/Users/petermakhnatch/Developer/eval-lab-runs/2026-12-02-repo-suites-pilot"
DEFAULT_OVERLAY = "/tmp/rs-omp-overlay.yml"
DEFAULT_TIMEOUT_SEC = 540.0
DEFAULT_MODEL = "kimi-code/k3.1-pro:high"
REVIEWER_MODEL = "anthropic/claude-opus-5-5:high"
REVIEWER_TIMEOUT_CAP = 240.0
DIFF_TIMEOUT_SEC = 60.0
MODES = ("team", "silent", "solo", "sequential", "review-loop", "falsify-loop", "team-falsify", *mini_swarm_adapter.MODES)
ORCHESTRATED = ("sequential", "review-loop", "falsify-loop", *mini_swarm_adapter.MODES)
MAX_SEATS = 8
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
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    cancelled: bool = False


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
    argv = docker_smoke._compose_argv(trial, "exec", "-T", seat, "sh")
    cmd = " ".join(shlex.quote(arg) for arg in argv)
    exports = " ".join(f"{shlex.quote(k)}={shlex.quote(v)}" for k, v in trial.env.items() if k == "CONTEXT_DIR")
    prefix = f"export {exports}\n" if exports else ""
    body = f'if [ "$#" -gt 0 ]; then\n  exec {cmd} -c "$*"\nelse\n  exec {cmd} -s\nfi\n'
    wrapper.write_text("#!/bin/sh\nset -eu\n" + prefix + body, encoding="utf-8")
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


def _agy_argv(model: str, seat_dir: Path, prompt: str, timeout_sec: float, read_only: bool) -> list[str]:
    assert model, "agy model must be non-empty"
    access = [] if read_only else ["--dangerously-skip-permissions"]
    dirs = [] if read_only else ["--add-dir", str(seat_dir)]
    timeout = f"{int(timeout_sec)}s"
    return ["agy", "--model", model, "--effort", "low", *access, "--disable-slash-commands", *dirs, "--print-timeout", timeout, f"-p={prompt}"]


def _omp_argv(run: _Run, model: str, seat_dir: Path, stem: str, prompt: str, read_only: bool) -> list[str]:
    session = run.out_dir / f"omp-session-{stem}"
    session.mkdir(parents=True, exist_ok=True)
    tools = ["--no-tools"] if read_only else ["--no-tools", "--tools=bash"]
    config = [] if run.overlay is None else [f"--config={run.overlay}"]
    system = falsify_loop.FALSIFIER_SYSTEM if stem == "falsifier" else REVIEWER_SYSTEM if read_only else WRITER_SYSTEM
    return [
        "omp", "-p", f"--model={model}", "--no-skills", *tools, "--no-pty", "--offline", "--mode=json",
        *config, f"--session-dir={session}", f"--system-prompt={system}", f"--cwd={seat_dir}", prompt,
    ]


def _spawn(run: _Run, argv: list[str], cwd: Path, out_log: Path, err_log: Path, timeout_sec: float) -> tuple[int, bool]:
    with out_log.open("w", encoding="utf-8") as fout, err_log.open("w", encoding="utf-8") as ferr:
        if run.cancelled:
            raise InterruptedError("seat cancelled before launch")
        proc = subprocess.Popen(argv, cwd=cwd, env=run.env, stdin=subprocess.DEVNULL, stdout=fout, stderr=ferr, start_new_session=True)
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


def _seat_usage(path: Path, plain: bool) -> tuple[int | None, int | None]:
    tokens_in = tokens_out = 0
    reported = False
    if path.is_file():
        with path.open("rb") as stream:
            remaining = os.fstat(stream.fileno()).st_size
            while remaining > 0:
                raw = stream.readline(remaining)
                if not raw:
                    break
                remaining -= len(raw)
                line = raw.decode("utf-8", errors="replace")
                if plain:
                    inputs = trace_audit.TOKEN_IN_RE.findall(line)
                    outputs = trace_audit.TOKEN_OUT_RE.findall(line)
                    reported |= bool(inputs or outputs)
                    tokens_in += sum(map(int, inputs))
                    tokens_out += sum(map(int, outputs))
                elif '"message_end"' in line:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "message_end":
                        continue
                    msg = event.get("message")
                    if isinstance(msg, dict) and msg.get("role") == "assistant":
                        counts = trace_audit._usage(event, msg)
                        reported |= bool(msg.get("usage") or any(counts))
                        tokens_in += counts[0]
                        tokens_out += counts[1]
    return (tokens_in, tokens_out) if reported else (None, None)


def _run_seat(run: _Run, stem: str, model_spec: str, seat_dir: Path, prompt: str, timeout_sec: float, read_only: bool = False) -> dict[str, Any]:
    assert stem and model_spec and timeout_sec > 0
    record: dict[str, Any] = {"seat": stem, "model": model_spec, "exit_code": None, "timed_out": False, "seconds": 0.0, "tokens_in": 0, "tokens_out": 0}
    run.results[stem] = record
    started = time.monotonic()
    logs = (run.out_dir / f"{stem}.stdout.log", run.out_dir / f"{stem}.stderr.log")
    try:
        seat_dir.mkdir(parents=True, exist_ok=True)
        if model_spec.startswith("agy:"):
            argv = _agy_argv(model_spec.split(":", 1)[1], seat_dir, prompt, timeout_sec, read_only)
        else:
            argv = _omp_argv(run, model_spec, seat_dir, stem, prompt, read_only)
        rc, timed_out = _spawn(run, argv, seat_dir, *logs, timeout_sec)
        record.update(exit_code=rc, timed_out=timed_out)
        if timed_out:
            raise TimeoutError(f"{stem} exceeded {timeout_sec:g}s")
        if rc != 0:
            raise RuntimeError(f"{stem} exited with status {rc}")
        return record
    finally:
        record["seconds"] = round(time.monotonic() - started, 2)
        record["tokens_in"], record["tokens_out"] = _seat_usage(logs[0], model_spec.startswith("agy:"))


def _message_text(event: Any) -> str:
    if not isinstance(event, dict) or event.get("type") != "message_end":
        return ""
    message = event.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content if content.strip() else ""
    if not isinstance(content, list):
        return ""
    text = "\n".join(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
    return text if text.strip() else ""


def _extract_assistant_text(log_path: Path) -> str:
    if not log_path.is_file():
        return ""
    raw = log_path.read_text(encoding="utf-8", errors="replace")
    last = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        last = _message_text(event) or last
    return last or raw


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


def _mode_models(mode: str, seats: Sequence[str], raw_specs: Sequence[str]) -> dict[str, str]:
    if mode in mini_swarm_adapter.MODES:
        return mini_swarm_adapter.resolve_models(mode, raw_specs, _resolve_seat_models, DEFAULT_MODEL, REVIEWER_MODEL)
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
    if run.orch_mode in mini_swarm_adapter.MODES:
        falsify = run.orch_mode == "mini-swarm-falsify"
        return mini_swarm_adapter.run_mini_swarm(run, wrapper, seat_dir, instr, _run_seat, _build_prompt, _extract_assistant_text, falsify=falsify)
    if run.orch_mode == "falsify-loop":
        return falsify_loop.run_falsify_loop(run, wrapper, seat_dir, instr, _run_seat, _build_prompt, _extract_assistant_text)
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
    findings = _parse_review_json(_extract_assistant_text(run.out_dir / "reviewer.stdout.log"))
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
    (run.out_dir / "heartbeat.json").write_text(text, encoding="utf-8")


@contextlib.contextmanager
def _attempt(errors: list[str], stage: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        errors.append(f"{stage}: {type(exc).__name__}: {' '.join(str(exc).split())[:2000]}")


def _copy_outputs(trial: docker_smoke.Trial, out_dir: Path, errors: list[str]) -> None:
    pairs = [(trial.host / "verifier" / name, out_dir / name) for name in ("reward.json", "details.json", "test-stdout.txt")]
    pairs.append((trial.host / "artifacts" / docker_smoke.EVENTS, out_dir / "events.jsonl"))
    pairs.append((trial.host / "artifacts/logs/world/repo.bundle", out_dir / "repo.bundle"))
    for source, target in pairs:
        with _attempt(errors, target.name):
            if source.is_file():
                shutil.copy2(source, target)


def _execute(run: _Run) -> dict[str, Any]:
    errors: list[str] = []
    outcome: dict[str, Any] = {"seats": run.results, "reward": None, "details": {}, "teardown_errors": [], "stray": []}
    interrupted = prepared = False

    def interrupt(signum: int, frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = run.cancelled = True

    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        with _attempt(errors, "trial"):
            docker_smoke._prepare(run.trial)
            prepared = True
            docker_smoke._start(run.trial)
            _write_heartbeat(run)
            if not interrupted and run.orch_mode == "team-falsify":
                falsify_loop.run_team_falsify(run, _run_parallel, _run_seat, _write_seat_wrapper, _build_prompt, _extract_assistant_text)
            elif not interrupted:
                (_run_orchestrated if run.orch_mode in ORCHESTRATED else _run_parallel)(run)
        if prepared:
            for seat in run.seats:
                with _attempt(errors, f"{seat}.diff"):
                    _snapshot(run, seat)
            with _attempt(errors, "collect"):
                docker_smoke._collect(run.trial)
            events = run.trial.host / "artifacts" / docker_smoke.EVENTS
            if errors and not events.is_file():
                with _attempt(errors, "partial events"):
                    events.parent.mkdir(parents=True, exist_ok=True)
                    docker_smoke._compose(run.trial, "cp", f"main:/{docker_smoke.EVENTS}", str(events))
            if not errors and not interrupted:
                with _attempt(errors, "verify"):
                    outcome["reward"], outcome["details"] = docker_smoke._verify(run.trial)
    finally:
        try:
            try:
                _copy_outputs(run.trial, run.out_dir, errors)
            finally:
                with _attempt(errors, "teardown"):
                    outcome["teardown_errors"] = docker_smoke._teardown(run.trial)
                with _attempt(errors, "stray"):
                    outcome["stray"] = docker_smoke._stray(run.trial.project)
        finally:
            signal.signal(signal.SIGINT, previous)
    if outcome["teardown_errors"] or outcome["stray"]:
        errors.append("Docker cleanup incomplete")
    if interrupted:
        errors.insert(0, "SIGINT")
    outcome.update(error="; ".join(errors) or None, interrupted=interrupted)
    return outcome


def _make_trial(root: Path, content: spec.TaskContent, base_mode: str, run_id: str) -> docker_smoke.Trial:
    builder.generate(root / "tasks", modes=(base_mode,))
    task_dir = root / "tasks" / spec.task_dir_name(content, base_mode)
    config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    tokens = builder.seat_tokens(content, base_mode, builder.DEFAULT_TOKEN_SEED)
    env = {**os.environ, **config["environment"].get("env", {}), "CONTEXT_DIR": str(task_dir / "environment")}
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
        **{key: details.get(key) for key in ("failures", "checks", "chain_ok", "gates")},
    }


def _maybe_ingest(db: str | None, out_dir: Path) -> None:
    if not db:
        return
    store = importlib.import_module(".store", __package__)
    store.ingest_path(Path(db), out_dir)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m repo_suites run")
    parser.add_argument("--task", required=True)
    parser.add_argument("--mode", choices=MODES, required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--out-root", default=DEFAULT_OUT_ROOT)
    parser.add_argument("--skip-existing", action="store_true", help="print a successful saved summary instead of running the trial")
    parser.add_argument("--seat-model", action="append", default=[], help="seat=model, or a bare default model")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SEC)
    parser.add_argument("--extra-prompt", default="")
    parser.add_argument("--omp-overlay", default=DEFAULT_OVERLAY)
    parser.add_argument("--db", default=None)
    parser.add_argument("--no-scrub-env", action="store_true")
    return parser


def _print_existing(out_dir: Path) -> bool:
    path = out_dir / "summary.json"
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
        saved = json.loads(text)
    except (ValueError, FileNotFoundError):
        return False
    if not isinstance(saved, dict) or "error" not in saved or saved["error"] is not None:
        return False
    print(text.rstrip("\n"), flush=True)
    return True


def _run_new(args: argparse.Namespace, out_dir: Path, state: Path) -> int:
    if not 0 < args.timeout <= 86400:
        raise ValueError(f"--timeout must be in (0, 86400]: {args.timeout}")
    contents = {content.name: content for content in builder.all_contents()}
    if args.task not in contents:
        raise ValueError(f"unknown task {args.task!r}; expected one of {', '.join(sorted(contents))}")
    content = contents[args.task]
    base_mode = "team" if args.mode == "team-falsify" else ("solo" if args.mode in ORCHESTRATED else args.mode)
    seats = tuple(spec.seats_for(content, base_mode))
    seat_models = _mode_models(args.mode, seats, args.seat_model)
    overlay = Path(args.omp_overlay) if args.omp_overlay and Path(args.omp_overlay).is_file() else None
    env = dict(os.environ) if args.no_scrub_env else _scrubbed_env()
    if out_dir.exists():
        out_dir.rename(state / f"previous-{secrets.token_hex(8)}")
    out_dir.mkdir()
    run_id = f"rs-pilot-{secrets.token_hex(8)}"
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="rs-pilot-", ignore_cleanup_errors=True) as raw:
        root = Path(raw).resolve()
        trial = _make_trial(root, content, base_mode, run_id)
        run = _Run(trial, root, out_dir, base_mode, args.mode, seats, seat_models, args.extra_prompt, args.timeout, env, overlay)
        outcome = _execute(run)
    summary = _summary(args, run, outcome, round(time.monotonic() - started, 2))
    text = json.dumps(summary, indent=2, sort_keys=True)
    _atomic_text(out_dir / "summary.json", text + "\n")
    print(text, flush=True)
    _maybe_ingest(args.db, out_dir)
    return 130 if outcome["interrupted"] else int(outcome["error"] is not None)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(None if argv is None else list(argv))
    label = args.label
    if label in ("", ".", "..", ".runner-state") or Path(label).name != label:
        raise ValueError(f"invalid output label: {label!r}")
    out_dir = Path(args.out_root).resolve() / label
    if args.skip_existing and _print_existing(out_dir):
        return 0
    state = out_dir.parent / ".runner-state" / label
    state.mkdir(parents=True, exist_ok=True)
    with (state / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"trial label already in use: {label!r}") from None
        if args.skip_existing and _print_existing(out_dir):
            return 0
        return _run_new(args, out_dir, state)
