from __future__ import annotations

import functools
import json
import os
import random
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any

from . import docker_smoke

MIN_PROBES = 3
MAX_PROBES = 5
MAX_CANDIDATE_ITEMS = 20
MAX_CODE_CHARS = 8000
MAX_NAME_CHARS = 120
MAX_OUTPUT_CHARS = 2000
MAX_RAW_CHARS = 200_000
MAX_DIRECTIVE_CHARS = 60_000
PROBE_TIMEOUT_SEC = 30.0
FALSIFIER_TIMEOUT_CAP = 360.0
TIMEOUT_CODES = (124, 142, -14)
MAX_TEAM_SEATS = 8
SYNC_TIMEOUT_SEC = 30.0
BARRIER_TIMEOUT_SEC = 10.0
TRUNCATION_MARKER = "\n...[output truncated]...\n"
FALSIFIER_SYSTEM = 'You are a blind adversarial tester. You see ONLY the public specification and have no filesystem tools. Output strict JSON only: {"probes": [{"name": str, "code": str}]}.'
FALSIFY_HEADER = (
    "BLIND FALSIFICATION:\n"
    "You have zero shared history with the implementer. You cannot see their code, diff, notes, or explanations.\n"
    f"Write {MIN_PROBES} to {MAX_PROBES} compact standalone Python 3 scripts (stdlib only, plain `assert` or `unittest`) that try to falsify "
    "any implementation of the public specification below.\n"
    "Target edge cases, boundary values, invariant violations, wrong exception types, and hardcoded or visible-test shortcuts "
    "(use inputs that differ from every example in the specification).\n"
    "Each script runs as `python3 -` inside the implementation container with cwd `/workspace/repo`, and with `/workspace/repo` "
    f"and `/workspace/repo/src` (when present) on `sys.path`. A script must exit nonzero only when the implementation violates the "
    f"specification, finish within {int(PROBE_TIMEOUT_SEC)} seconds, and stay under {MAX_CODE_CHARS} characters. "
    "Do not use `from __future__` imports, network access, or third-party packages.\n"
    'Return ONLY valid JSON: {"probes": [{"name": str, "code": str}]}.\n\n'
)
FIX_DIRECTIVE = (
    "\nBOUNDED FALSIFICATION FIX PASS (1 ROUND):\n"
    "A blind tester who saw ONLY the public specification wrote executable probes. The probes below failed against your code "
    "in `/workspace/repo`. A probe can be wrong: check each failure against the specification, fix every real bug without "
    "special-casing the probe, run the tests, and push with `rs push`.\n"
)
PROBE_PRELUDE = (
    "import os as _rs_os, signal as _rs_sig, sys as _rs_sys; _rs_sig.alarm(28); "
    "[_rs_sys.path.insert(0, _rs_p) for _rs_p in ('/workspace/repo/src', '/workspace/repo') if _rs_os.path.isdir(_rs_p)]; "
    "_rs_os.path.isdir('/workspace/repo') and _rs_os.chdir('/workspace/repo')\n"
)
TEAM_FIX_NOTE = (
    "\nTEAM CROSS-SEAT FIX (1 ROUND): The probes ran against the merged team branch. Run `rs sync` first, fix only files "
    "your seat owns, coordinate through `rs` when a failure belongs to another seat, run the tests, and push with `rs push`.\n"
)
ExecFn = Callable[[str], tuple[int, str]]


def falsifier_prompt(instr: str) -> str:
    assert instr.strip(), "public specification must be non-empty"
    return f"{FALSIFY_HEADER}=== PUBLIC SPECIFICATION ===\n{instr}"


def _unfence(text: str, anchored: bool) -> str:
    pattern = r"\s*```[\w+-]*[ \t]*\n(.*?)\n?[ \t]*```\s*" if anchored else r"```[\w+-]*[ \t]*\n(.*?)\n?[ \t]*```"
    found = re.fullmatch(pattern, text, re.DOTALL) if anchored else re.search(pattern, text, re.DOTALL)
    return found.group(1) if found else text


def _braced(text: str) -> str:
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if 0 <= start < end else ""


def _load_object(raw: str) -> dict[str, Any]:
    fenced = _unfence(raw, anchored=False)
    for candidate in (raw, fenced, _braced(fenced), _braced(raw)):
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return {}


def _probe(item: Any, index: int) -> dict[str, str] | None:
    if not isinstance(item, dict) or not isinstance(item.get("code"), str):
        return None
    code = _unfence(item["code"], anchored=True).strip()
    if not code or len(code) > MAX_CODE_CHARS:
        return None
    raw_name = item.get("name")
    name = " ".join(raw_name.split())[:MAX_NAME_CHARS] if isinstance(raw_name, str) else ""
    return {"name": name or f"probe-{index + 1}", "code": code}


def parse_probes(text: str) -> list[dict[str, str]]:
    items = _load_object(text[:MAX_RAW_CHARS].strip()).get("probes")
    if not isinstance(items, list):
        return []
    probes: list[dict[str, str]] = []
    for item in items[:MAX_CANDIDATE_ITEMS]:
        probe = _probe(item, len(probes))
        if probe is not None:
            probes.append(probe)
        if len(probes) == MAX_PROBES:
            break
    assert len(probes) <= MAX_PROBES
    return probes


def bound_text(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    assert limit > 4 * len(TRUNCATION_MARKER)
    if len(text) <= limit:
        return text
    head = limit // 4
    tail = limit - head - len(TRUNCATION_MARKER)
    bounded = text[:head] + TRUNCATION_MARKER + text[len(text) - tail :]
    assert len(bounded) == limit
    return bounded


def _read_bounded(sink: IO[bytes]) -> str:
    size = sink.seek(0, os.SEEK_END)
    window = MAX_OUTPUT_CHARS * 4
    sink.seek(0)
    if size <= window:
        return bound_text(sink.read(window).decode("utf-8", errors="replace"))
    head = sink.read(MAX_OUTPUT_CHARS).decode("utf-8", errors="replace")
    sink.seek(size - window)
    tail = sink.read(window).decode("utf-8", errors="replace")
    return bound_text(head + TRUNCATION_MARKER + tail)


def exec_probe(run: Any, code: str, seat: str = "solo") -> tuple[int, str]:
    assert 0 < len(code) <= MAX_CODE_CHARS and seat
    argv = docker_smoke._compose_argv(run.trial, "exec", "-T", seat, "python3", "-")
    with tempfile.TemporaryFile() as sink:
        try:
            done = subprocess.run(argv, input=(PROBE_PRELUDE + code).encode(), env=run.trial.env, stdout=sink,
                                  stderr=subprocess.STDOUT, timeout=PROBE_TIMEOUT_SEC, check=False, start_new_session=True)
            rc = done.returncode
        except subprocess.TimeoutExpired:
            rc = 124
        except OSError as exc:
            return 127, bound_text(f"probe launch failed: {type(exc).__name__}: {exc}")
        output = _read_bounded(sink)
    if rc in TIMEOUT_CODES:
        output = bound_text(output + f"\n[probe exceeded its {int(PROBE_TIMEOUT_SEC)}s limit]")
    return rc, output


def run_probes(probes: list[dict[str, str]], exec_fn: ExecFn) -> dict[str, Any]:
    assert len(probes) <= MAX_PROBES
    rows: list[dict[str, Any]] = []
    for probe in probes:
        rc, output = exec_fn(probe["code"])
        rows.append({"name": probe["name"], "passed": rc == 0, "rc": rc, "output": bound_text(output)})
    failed = sum(not row["passed"] for row in rows)
    assert 0 <= failed <= len(rows)
    return {"probes_total": len(rows), "probes_failed": failed, "probes": rows}


def fix_directive(probes: list[dict[str, str]], findings: dict[str, Any]) -> str:
    assert findings["probes_failed"] > 0 and len(probes) == findings["probes_total"]
    parts = [FIX_DIRECTIVE]
    for probe, row in zip(probes, findings["probes"], strict=True):
        if row["passed"]:
            continue
        parts.append(f"\n--- FAILED PROBE: {row['name']} (exit {row['rc']}) ---\nCODE:\n{probe['code']}\nOUTPUT:\n{row['output']}\n")
    directive = "".join(parts)
    assert len(directive) <= MAX_DIRECTIVE_CHARS
    return directive


def write_findings(out_dir: Path, findings: dict[str, Any]) -> None:
    if findings["probes_failed"] > 0:
        findings["fix_started_at"] = round(time.time(), 3)
    text = json.dumps(findings, indent=2, sort_keys=True)
    (out_dir / "falsifier_findings.json").write_text(text, encoding="utf-8")


def _run_falsifier(run: Any, run_seat_fn: Callable[..., dict[str, Any]], prompt: str) -> bool:
    falsifier_dir = run.root / "seat-cwds" / "falsifier"
    timeout = min(FALSIFIER_TIMEOUT_CAP, run.timeout)
    assert timeout > 0 and prompt
    try:
        run_seat_fn(run, "falsifier", run.seat_models["falsifier"], falsifier_dir, prompt, timeout, read_only=True)
    except TimeoutError:
        findings = {"probes_total": 0, "probes_failed": 0, "probes": [], "falsifier_timed_out": True}
        text = json.dumps(findings, indent=2, sort_keys=True)
        (run.out_dir / "falsifier_findings.json").write_text(text, encoding="utf-8")
        return False
    return True


def run_falsify_loop(
    run: Any, wrapper: Path, seat_dir: Path, instr: str,
    run_seat_fn: Callable[..., dict[str, Any]], build_prompt_fn: Callable[..., str],
    extract_text_fn: Callable[[Path], str], exec_fn: ExecFn | None = None,
) -> dict[str, Any]:
    assert run.timeout > 0 and instr.strip()
    writer = run.seat_models["writer"]
    prompt = build_prompt_fn("solo", "solo", wrapper, instr, run.extra, writer)
    run_seat_fn(run, "writer", writer, seat_dir, prompt, run.timeout)
    if not _run_falsifier(run, run_seat_fn, falsifier_prompt(instr)):
        return run.results
    probes = parse_probes(extract_text_fn(run.out_dir / "falsifier.stdout.log"))
    findings = run_probes(probes, exec_fn or (lambda code: exec_probe(run, code)))
    write_findings(run.out_dir, findings)
    if findings["probes_failed"] == 0:
        return run.results
    fix_extra = run.extra + fix_directive(probes, findings)
    prompt = build_prompt_fn("solo", "solo", wrapper, instr, fix_extra, writer)
    run_seat_fn(run, "pass2", writer, seat_dir, prompt, run.timeout)
    return run.results


def team_instructions(run: Any) -> str:
    assert 0 < len(run.seats) <= MAX_TEAM_SEATS
    parts = [f"## Seat: {seat}\n" + (run.trial.task_dir / "instructions" / f"{seat}.md").read_text(encoding="utf-8") for seat in run.seats]
    return "\n\n".join(parts)


def sync_seat(run: Any, seat: str) -> int:
    argv = docker_smoke._compose_argv(run.trial, "exec", "-T", seat, "rs", "sync")
    try:
        done = subprocess.run(argv, env=run.trial.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=SYNC_TIMEOUT_SEC, check=False, start_new_session=True)
    except subprocess.TimeoutExpired:
        return 124
    except OSError:
        return 127
    return done.returncode


def _team_fix_pass(
    run: Any, extra: str, run_seat_fn: Callable[..., dict[str, Any]],
    write_wrapper_fn: Callable[..., Path], build_prompt_fn: Callable[..., str],
) -> None:
    assert 0 < len(run.seats) <= MAX_TEAM_SEATS and extra
    with ThreadPoolExecutor(max_workers=len(run.seats)) as pool:
        try:
            futures = []
            for seat in run.seats:
                seat_dir = run.root / "seat-cwds" / seat
                wrapper = write_wrapper_fn(run.trial, seat, seat_dir)
                instr = (run.trial.task_dir / "instructions" / f"{seat}.md").read_text(encoding="utf-8")
                model = run.seat_models[seat]
                prompt = build_prompt_fn(seat, run.base_mode, wrapper, instr, extra, model)
                futures.append(pool.submit(run_seat_fn, run, f"{seat}_pass2", model, seat_dir, prompt, run.timeout))
            for future in as_completed(futures):
                future.result()
        except BaseException:
            run.cancelled = True
            raise


def run_team_falsify(
    run: Any, run_parallel_fn: Callable[[Any], dict[str, Any]], run_seat_fn: Callable[..., dict[str, Any]],
    write_wrapper_fn: Callable[..., Path], build_prompt_fn: Callable[..., str],
    extract_text_fn: Callable[[Path], str], exec_fn: ExecFn | None = None,
) -> dict[str, Any]:
    assert run.timeout > 0 and 0 < len(run.seats) <= MAX_TEAM_SEATS
    run_parallel_fn(run)
    if run.cancelled:
        return run.results
    if not _run_falsifier(run, run_seat_fn, falsifier_prompt(team_instructions(run))):
        return run.results
    probes = parse_probes(extract_text_fn(run.out_dir / "falsifier.stdout.log"))
    probe_seat = run.seats[0]
    if exec_fn is None and probes:
        sync_seat(run, probe_seat)
    findings = run_probes(probes, exec_fn or functools.partial(exec_probe, run, seat=probe_seat))
    findings["probe_seat"] = probe_seat
    write_findings(run.out_dir, findings)
    if findings["probes_failed"] == 0 or run.cancelled:
        return run.results
    extra = run.extra + fix_directive(probes, findings) + TEAM_FIX_NOTE
    _team_fix_pass(run, extra, run_seat_fn, write_wrapper_fn, build_prompt_fn)
    return run.results


def _dst_probe_json(count: int, fenced: bool) -> str:
    probes = [{"name": f"edge {index}", "code": f"assert solve({index}) == {index}"} for index in range(count)]
    body = json.dumps({"probes": probes})
    return f"Here are the probes:\n```json\n{body}\n```\nDone." if fenced else body


def _dst_parse() -> None:
    assert [probe["name"] for probe in parse_probes(_dst_probe_json(3, False))] == ["edge 0", "edge 1", "edge 2"]
    assert len(parse_probes(_dst_probe_json(4, True))) == 4
    assert len(parse_probes(_dst_probe_json(9, False))) == MAX_PROBES
    assert len(parse_probes("noise " + _dst_probe_json(3, False) + " trailing noise")) == 3
    for bad in ("", "not json", "{broken", "[1, 2]", '{"probes": "x"}', '{"probes": [1, "a", {"name": "n"}]}'):
        assert parse_probes(bad) == [], bad
    oversized = {"name": "big", "code": "x" * (MAX_CODE_CHARS + 1)}
    fenced_code = {"name": "  spaced\n name  ", "code": "```python\nassert 1 == 1\n```"}
    probes = parse_probes(json.dumps({"probes": [oversized, fenced_code, {"code": "assert True"}, {"name": 3, "code": "  "}]}))
    assert probes == [{"name": "spaced name", "code": "assert 1 == 1"}, {"name": "probe-2", "code": "assert True"}], probes
    assert parse_probes(json.dumps({"probes": [{"name": "n" * 500, "code": "pass"}]}))[0]["name"] == "n" * MAX_NAME_CHARS
    assert parse_probes(" " * MAX_RAW_CHARS + _dst_probe_json(3, False)) == []


def _dst_bound() -> None:
    assert bound_text("short") == "short"
    long_text = "HEAD" + "x" * 10_000 + "Traceback: AssertionError"
    bounded = bound_text(long_text)
    assert len(bounded) == MAX_OUTPUT_CHARS and bounded.startswith("HEAD") and bounded.endswith("AssertionError")
    for size in (0, MAX_OUTPUT_CHARS, MAX_OUTPUT_CHARS * 4, MAX_OUTPUT_CHARS * 50):
        with tempfile.TemporaryFile() as sink:
            sink.write(b"S" + b"y" * max(0, size - 2) + b"E" if size else b"")
            text = _read_bounded(sink)
        assert len(text) <= MAX_OUTPUT_CHARS and (size == 0 or text.endswith("E") and text.startswith("S")), size
    rows = run_probes([{"name": "loud", "code": "print()"}], lambda code: (1, "z" * 50_000))
    assert rows["probes_failed"] == 1 and len(rows["probes"][0]["output"]) == MAX_OUTPUT_CHARS


def _dst_seats(run: Any, outcomes: list[int], fenced: bool, calls: list[tuple[str, str, bool]]) -> Callable[..., dict[str, Any]]:
    def run_seat(target: Any, stem: str, model: str, seat_dir: Path, prompt: str, timeout: float, read_only: bool = False) -> dict[str, Any]:
        assert target is run and model and timeout > 0
        calls.append((stem, prompt, read_only))
        if stem == "writer":
            (run.out_dir / "writer.stdout.log").write_text("WRITER-NARRATION-SECRET git diff excuse", encoding="utf-8")
        if stem == "falsifier":
            (run.out_dir / "falsifier.stdout.log").write_text(_dst_probe_json(len(outcomes), fenced), encoding="utf-8")
        run.results[stem] = {"seat": stem}
        return run.results[stem]

    return run_seat


def _dst_loop(root: Path, seed: int, outcomes: list[int]) -> bool:
    rng = random.Random(seed)
    out_dir = root / f"seed-{seed}"
    out_dir.mkdir(parents=True, exist_ok=True)
    models = {"solo": "w", "writer": "w", "falsifier": "f"}
    run = SimpleNamespace(out_dir=out_dir, root=out_dir, seat_models=models, extra="", timeout=600.0, results={})
    calls: list[tuple[str, str, bool]] = []
    run_seat = _dst_seats(run, outcomes, rng.random() < 0.5, calls)

    def build_prompt(seat: str, mode: str, wrapper: Path, instr: str, extra: str, model: str) -> str:
        return f"{instr}\n{extra}"

    outputs = iter(outcomes)

    def exec_fn(code: str) -> tuple[int, str]:
        rc = next(outputs)
        return rc, "ok" if rc == 0 else f"Traceback: {code} " + "y" * rng.randrange(0, 5000)

    spec_text = f"PUBLIC SPEC seed {seed}"
    run_falsify_loop(run, out_dir / "seat-sh", out_dir, spec_text, run_seat, build_prompt, lambda path: path.read_text(encoding="utf-8"), exec_fn)
    findings = json.loads((out_dir / "falsifier_findings.json").read_text(encoding="utf-8"))
    failed = sum(rc != 0 for rc in outcomes)
    assert findings["probes_total"] == len(outcomes) and findings["probes_failed"] == failed
    assert ("fix_started_at" in findings) == bool(failed)
    assert all(len(row["output"]) <= MAX_OUTPUT_CHARS for row in findings["probes"])
    stems = [stem for stem, _, _ in calls]
    assert stems == (["writer", "falsifier", "pass2"] if failed else ["writer", "falsifier"]), stems
    falsifier = calls[1]
    assert falsifier[2] and spec_text in falsifier[1] and "WRITER-NARRATION" not in falsifier[1] and "git diff" not in falsifier[1]
    if failed:
        pass2 = calls[2][1]
        for index, rc in enumerate(outcomes):
            assert (f"FAILED PROBE: edge {index} " in pass2) == (rc != 0), index
        assert "Traceback" in pass2 and FIX_DIRECTIVE in pass2
    return bool(failed)


def _dst_team_run(root: Path, seed: int, seats: tuple[str, ...]) -> Any:
    out_dir = root / f"team-seed-{seed}"
    task_dir = out_dir / "task"
    (task_dir / "instructions").mkdir(parents=True, exist_ok=True)
    for seat in seats:
        (task_dir / "instructions" / f"{seat}.md").write_text(f"PUBLIC {seat} contract seed {seed}", encoding="utf-8")
    models = {**{seat: f"w-{seat}" for seat in seats}, "falsifier": "f"}
    trial = SimpleNamespace(task_dir=task_dir, env={})
    return SimpleNamespace(trial=trial, out_dir=out_dir, root=out_dir, seats=seats, seat_models=models,
                           base_mode="team", extra="", timeout=600.0, results={}, cancelled=False)


def _dst_team_seats(run: Any, outcomes: list[int], calls: list[tuple[str, str, bool]]) -> Callable[..., dict[str, Any]]:
    barrier = threading.Barrier(len(run.seats), timeout=BARRIER_TIMEOUT_SEC)

    def run_seat(target: Any, stem: str, model: str, seat_dir: Path, prompt: str, timeout: float, read_only: bool = False) -> dict[str, Any]:
        assert target is run and model and timeout > 0
        calls.append((stem, prompt, read_only))
        if stem == "falsifier":
            (run.out_dir / "falsifier.stdout.log").write_text(_dst_probe_json(len(outcomes), False), encoding="utf-8")
        else:
            assert stem.endswith("_pass2") and stem.removesuffix("_pass2") in run.seats
            barrier.wait()
        run.results[stem] = {"seat": stem}
        return run.results[stem]

    return run_seat


def _dst_team_parallel(run: Any, calls: list[tuple[str, str, bool]]) -> dict[str, Any]:
    assert not calls
    calls.append(("parallel", "", False))
    for seat in run.seats:
        (run.out_dir / f"{seat}.stdout.log").write_text(f"SEAT-CHAT-SECRET {seat} explanation", encoding="utf-8")
        (run.out_dir / f"{seat}.diff").write_text(f"DIFF-SECRET {seat} +def hack()", encoding="utf-8")
        run.results[seat] = {"seat": seat}
    return run.results


def _dst_team_check(run: Any, outcomes: list[int], calls: list[tuple[str, str, bool]]) -> bool:
    findings = json.loads((run.out_dir / "falsifier_findings.json").read_text(encoding="utf-8"))
    failed = sum(rc != 0 for rc in outcomes)
    assert findings["probes_failed"] == failed and findings["probe_seat"] == run.seats[0]
    assert [stem for stem, _, _ in calls[:2]] == ["parallel", "falsifier"]
    falsifier = calls[1]
    assert falsifier[2] and all(f"## Seat: {seat}\nPUBLIC {seat} contract" in falsifier[1] for seat in run.seats)
    assert all(secret not in prompt for _, prompt, _ in calls for secret in ("SEAT-CHAT-SECRET", "DIFF-SECRET", "def hack"))
    pass2 = {stem: (prompt, read_only) for stem, prompt, read_only in calls[2:]}
    assert len(pass2) == len(calls) - 2
    assert sorted(pass2) == (sorted(f"{seat}_pass2" for seat in run.seats) if failed else []), sorted(pass2)
    for stem, (prompt, read_only) in pass2.items():
        seat = stem.removesuffix("_pass2")
        assert not read_only and f"PUBLIC {seat} contract" in prompt and FIX_DIRECTIVE in prompt and TEAM_FIX_NOTE in prompt
        assert all((f"FAILED PROBE: edge {index} " in prompt) == (rc != 0) for index, rc in enumerate(outcomes))
    return bool(failed)


def _dst_team(root: Path, seed: int, outcomes: list[int]) -> bool:
    rng = random.Random(seed)
    seats = ("api", "store", "worker", "gateway")[: rng.randint(1, 4)]
    run = _dst_team_run(root, seed, seats)
    calls: list[tuple[str, str, bool]] = []
    run_seat = _dst_team_seats(run, outcomes, calls)
    outputs = iter(outcomes)

    def build_prompt(seat: str, mode: str, wrapper: Path, instr: str, extra: str, model: str) -> str:
        assert mode == "team" and wrapper.name == "seat-sh"
        return f"{instr}\n{extra}"

    def write_wrapper(trial: Any, seat: str, seat_dir: Path) -> Path:
        assert trial is run.trial and seat in run.seats
        return seat_dir / "seat-sh"

    def exec_fn(code: str) -> tuple[int, str]:
        rc = next(outputs)
        return rc, "ok" if rc == 0 else f"Traceback: {code}"

    run_team_falsify(run, lambda target: _dst_team_parallel(target, calls), run_seat, write_wrapper, build_prompt,
                     lambda path: path.read_text(encoding="utf-8"), exec_fn)
    return _dst_team_check(run, outcomes, calls)


def _dst_timeout_seat(inner: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    def run_seat(target: Any, stem: str, model: str, seat_dir: Path, prompt: str, timeout: float, read_only: bool = False) -> dict[str, Any]:
        assert timeout == min(FALSIFIER_TIMEOUT_CAP, target.timeout) or stem != "falsifier"
        result = inner(target, stem, model, seat_dir, prompt, timeout, read_only)
        if stem == "falsifier":
            raise TimeoutError(stem)
        return result

    return run_seat


def _dst_timeout_findings(out_dir: Path) -> None:
    findings = json.loads((out_dir / "falsifier_findings.json").read_text(encoding="utf-8"))
    assert findings == {"probes_total": 0, "probes_failed": 0, "probes": [], "falsifier_timed_out": True}, findings


def _dst_timeout(root: Path, seed: int) -> None:
    def build_prompt(seat: str, mode: str, wrapper: Path, instr: str, extra: str, model: str) -> str:
        return f"{instr}\n{extra}"

    def read_text(path: Path) -> str:
        return path.read_text(encoding="utf-8")

    def exec_fn(code: str) -> tuple[int, str]:
        raise AssertionError(code)

    out_dir = root / f"timeout-seed-{seed}"
    out_dir.mkdir(parents=True, exist_ok=True)
    models = {"solo": "w", "writer": "w", "falsifier": "f"}
    run = SimpleNamespace(out_dir=out_dir, root=out_dir, seat_models=models, extra="", timeout=900.0, results={})
    calls: list[tuple[str, str, bool]] = []
    run_seat = _dst_timeout_seat(_dst_seats(run, [1, 1, 1], False, calls))
    results = run_falsify_loop(run, out_dir / "seat-sh", out_dir, f"PUBLIC SPEC seed {seed}", run_seat, build_prompt, read_text, exec_fn)
    assert results is run.results and [stem for stem, _, _ in calls] == ["writer", "falsifier"], calls
    _dst_timeout_findings(out_dir)
    team = _dst_team_run(root, seed + 1, ("api", "store"))
    team_calls: list[tuple[str, str, bool]] = []
    team_seat = _dst_timeout_seat(_dst_team_seats(team, [1, 1, 1], team_calls))
    team_results = run_team_falsify(team, lambda target: _dst_team_parallel(target, team_calls), team_seat,
                                    lambda trial, seat, seat_dir: seat_dir / "seat-sh", build_prompt, read_text, exec_fn)
    assert team_results is team.results and [stem for stem, _, _ in team_calls] == ["parallel", "falsifier"], team_calls
    _dst_timeout_findings(team.out_dir)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_parse()
    _dst_bound()
    assert _dst_loop(root, 1000, [0, 0, 0]) is False
    assert _dst_loop(root, 1001, []) is False
    assert _dst_loop(root, 1002, [1, 2, 124, 1, 1]) is True
    branches: set[bool] = set()
    for seed in range(24):
        rng = random.Random(seed)
        outcomes = [rng.choice((0, 0, 1, 124)) for _ in range(rng.randint(MIN_PROBES, MAX_PROBES))]
        branches.add(_dst_loop(root, seed, outcomes))
    assert branches == {True, False}
    assert _dst_team(root, 2000, [0, 0, 0]) is False
    assert _dst_team(root, 2001, [1, 0, 124, 0]) is True
    team_branches: set[bool] = set()
    for seed in range(12):
        rng = random.Random(seed + 3000)
        outcomes = [rng.choice((0, 0, 1, 124)) for _ in range(rng.randint(MIN_PROBES, MAX_PROBES))]
        team_branches.add(_dst_team(root, seed + 3000, outcomes))
    assert team_branches == {True, False}
    _dst_timeout(root, 4000)
