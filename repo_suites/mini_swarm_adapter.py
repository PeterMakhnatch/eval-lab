from __future__ import annotations

import importlib
import json
import random
import re
import shlex
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import docker_smoke, falsify_loop

MODES = ("mini-swarm", "mini-swarm-falsify")
WORKERS = 3
MAX_WORKERS = 8
MAX_GOALS = 12
MAX_GOAL_CHARS = 160
MAX_COMPACT_CHARS = 2400
MAX_EVENT_BYTES = 4 * 1024 * 1024
MAX_DIFF_BYTES = 1024 * 1024
SHELL_TIMEOUT_SEC = 60.0
DST_TIMEOUT_SEC = 30.0
EMPTY_RC = 3
REJECT_RC = 2
QUEUE_PATH = "/tmp/swarm_q.py"
EVENTS_PATH = "/tmp/swarm_events.jsonl"
GOAL_RE = re.compile(r"^##\s+(.+?)\s*$")
FALLBACK_GOALS = (
    "implement every requirement of the specification",
    "cover boundary values and error paths with tests",
)
FINAL_GOAL = "integrate: rs sync, run the whole test suite, fix cross-section breakage, rs push"
CLONE_SCRIPT = "rs clone\n"
EVENTS_SCRIPT = f"head -c {MAX_EVENT_BYTES} {EVENTS_PATH}\n"
SWARM_DIFF_SCRIPT = f"""cd /workspace/repo
base=$(rs whoami 2>/dev/null | python3 -c 'import json, sys; print(json.load(sys.stdin)["base"])' 2>/dev/null) || base=HEAD
[ -n "$base" ] || base=HEAD
git -c core.hooksPath=/dev/null diff --no-ext-diff --no-textconv --no-color --stat --patch "$base" -- | head -c {MAX_DIFF_BYTES}
"""
COMPACT_TEMPLATE = """
MINI-SWARM WORKER `{worker}` (--compact). {workers} concurrent worker(s) share ONE checkout `/workspace/repo` in this container.
`/workspace/repo` is already cloned: do not run `rs clone`.
QUEUE (atomic, file-locked; it is the only coordination channel):
  python3 {queue} status
  python3 {queue} claim {worker}
  python3 {queue} done <id> {worker}
  python3 {queue} add '<new sub-goal>'
LOOP: claim 1 item, finish it, run the relevant tests, stage only the paths you changed (`git add <paths>`), commit with a clean message, `rs push` (run `rs sync` and retry if the push is rejected), then mark the item done.
`claim` exits {empty} when no item is open. Then run `status`: stop only when every item is done; otherwise wait 20 seconds and claim again.
Never work on an item that another worker claimed. Never run `git reset`, `git checkout --`, `git stash`, or `git clean`. Retry after a short sleep when `.git/index.lock` exists.
COMPACT CONTEXT: keep every output short (`| head -n 60`, `| tail -n 40`, `grep -n`), never print whole large files or logs, and read `status` instead of remembering queue state.
"""
SWARM_QUEUE_SCRIPT = r'''import fcntl
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "swarm_q.json")
LOCK = os.path.join(BASE, "swarm_q.lock")
EVENTS = os.path.join(BASE, "swarm_events.jsonl")
MAX_ITEMS = 64
MAX_TITLE = 300
USAGE = "usage: swarm_q.py init | add TITLE | claim WORKER [ID] | done ID WORKER | status"


def load():
    if not os.path.exists(STATE):
        return {"items": []}
    with open(STATE, encoding="utf-8") as handle:
        return json.load(handle)


def save(state):
    temp = STATE + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, STATE)


def find(items, wanted):
    return [item for item in items if str(item["id"]) == wanted]


def act(state, op, args):
    items = state["items"]
    if op == "init" and not args:
        state["items"] = []
        return 0, {"items": 0}
    if op == "add" and args:
        title = " ".join(" ".join(args).split())[:MAX_TITLE]
        if not title or len(items) >= MAX_ITEMS:
            return 2, {"error": "add rejected", "title": title}
        item = {"id": len(items) + 1, "title": title, "state": "open", "worker": None}
        items.append(item)
        return 0, item
    if op == "claim" and len(args) in (1, 2) and args[0]:
        pool = items if len(args) == 1 else find(items, args[1])
        free = [item for item in pool if item["state"] == "open"]
        if not free:
            return 3, {"error": "nothing to claim", "worker": args[0]}
        free[0].update(state="claimed", worker=args[0])
        return 0, free[0]
    if op == "done" and len(args) == 2:
        match = find(items, args[0])
        if not match or match[0]["state"] != "claimed" or match[0]["worker"] != args[1]:
            return 2, {"error": "not claimed by this worker", "id": args[0], "worker": args[1]}
        match[0]["state"] = "done"
        return 0, match[0]
    if op == "status" and not args:
        counts = {name: sum(item["state"] == name for item in items) for name in ("open", "claimed", "done")}
        return 0, {"counts": counts, "items": items}
    return 64, {"error": USAGE}


def main(argv):
    op, args = (argv[0], argv[1:]) if argv else ("", [])
    with open(LOCK, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load()
        rc, out = act(state, op, args)
        if rc == 0 and op != "status":
            save(state)
        if op in ("init", "add", "claim", "done"):
            fields = {key: out[key] for key in ("id", "worker", "title", "error") if key in out}
            record = {"ts": round(time.time(), 3), "op": op, "ok": rc == 0, "pid": os.getpid(), **fields}
            with open(EVENTS, "a", encoding="utf-8") as events:
                events.write(json.dumps(record, sort_keys=True) + "\n")
    print(json.dumps(out, sort_keys=True))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''
SwarmExec = Callable[[str, str], tuple[int, str]]


def resolve_models(
    mode: str, raw_specs: Sequence[str], resolve_fn: Callable[..., dict[str, str]],
    default_model: str, reviewer_model: str,
) -> dict[str, str]:
    assert mode in MODES and default_model and reviewer_model
    roles = ("worker", "falsifier") if mode == "mini-swarm-falsify" else ("worker",)
    keys = [item.rpartition("=")[0].strip() for item in raw_specs]
    worker = resolve_fn(("worker",), [item for item, key in zip(raw_specs, keys, strict=True) if key != "falsifier"], default_model)
    result = {"solo": worker["worker"], "worker": worker["worker"]}
    if "falsifier" in roles:
        named = [item for item, key in zip(raw_specs, keys, strict=True) if key == "falsifier"]
        result["falsifier"] = resolve_fn(("falsifier",), named, reviewer_model)["falsifier"]
    unknown = sorted({key for item, key in zip(raw_specs, keys, strict=True) if "=" in item} - set(roles))
    if unknown:
        raise ValueError(f"--seat-model names unknown seats for {mode}: {', '.join(unknown)}; expected {', '.join(roles)}")
    assert set(result) == {"solo", *roles}
    return result


def sub_goals(instr: str) -> list[str]:
    assert instr.strip(), "public specification must be non-empty"
    goals: list[str] = []
    for line in instr.splitlines():
        found = GOAL_RE.match(line)
        title = " ".join(found.group(1).split())[:MAX_GOAL_CHARS] if found else ""
        if title and f"deliver section: {title}" not in goals:
            goals.append(f"deliver section: {title}")
        if len(goals) == MAX_GOALS - 1:
            break
    goals = [*(goals or FALLBACK_GOALS), FINAL_GOAL]
    assert 0 < len(goals) <= MAX_GOALS
    return goals


def compact_directive(worker: str, workers: int) -> str:
    assert worker and 0 < workers <= MAX_WORKERS
    text = COMPACT_TEMPLATE.format(worker=worker, workers=workers, queue=QUEUE_PATH, empty=EMPTY_RC)
    assert len(text) <= MAX_COMPACT_CHARS
    return text


def add_script(titles: Sequence[str]) -> str:
    assert 0 < len(titles) <= MAX_GOALS
    return "set -eu\n" + "".join(f"python3 {QUEUE_PATH} add {shlex.quote(title)} >/dev/null\n" for title in titles)


def install_script(goals: Sequence[str]) -> str:
    assert SWARM_QUEUE_SCRIPT.endswith("\n") and "SWARM_QUEUE_EOF" not in SWARM_QUEUE_SCRIPT
    head = f"set -eu\ncat > {QUEUE_PATH} <<'SWARM_QUEUE_EOF'\n{SWARM_QUEUE_SCRIPT}SWARM_QUEUE_EOF\n"
    reset = f"rm -f {EVENTS_PATH}\npython3 {QUEUE_PATH} init >/dev/null\n"
    return head + reset + add_script(goals).removeprefix("set -eu\n") + f"python3 {QUEUE_PATH} status\n"


def container_exec(run: Any) -> SwarmExec:
    def execute(program: str, payload: str) -> tuple[int, str]:
        assert program in ("sh", "python3") and payload
        if program == "python3":
            return falsify_loop.exec_probe(run, payload)
        argv = docker_smoke._compose_argv(run.trial, "exec", "-T", "solo", "sh")
        try:
            done = subprocess.run(argv, input=payload.encode(), env=run.trial.env, capture_output=True,
                                  timeout=SHELL_TIMEOUT_SEC, check=False, start_new_session=True)
        except subprocess.TimeoutExpired:
            return 124, f"container shell exceeded {SHELL_TIMEOUT_SEC:g}s"
        except OSError as exc:
            return 127, f"container shell launch failed: {type(exc).__name__}: {exc}"
        return done.returncode, done.stdout.decode("utf-8", errors="replace")

    return execute


def _checked(exec_fn: SwarmExec, script: str, stage: str) -> str:
    rc, output = exec_fn("sh", script)
    if rc != 0:
        raise RuntimeError(f"{stage} failed with status {rc}: {falsify_loop.bound_text(output, 500)}")
    return output


def _best_effort_copy(run: Any, exec_fn: SwarmExec, script: str, name: str) -> bool:
    try:
        rc, output = exec_fn("sh", script)
        if rc == 0:
            (run.out_dir / name).write_text(output, encoding="utf-8")
        return rc == 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _run_workers(
    run: Any, wrapper: Path, seat_dir: Path, instr: str,
    run_seat_fn: Callable[..., dict[str, Any]], build_prompt_fn: Callable[..., str], stems: Sequence[str],
) -> None:
    assert 0 < len(stems) <= MAX_WORKERS and len(set(stems)) == len(stems)
    model = run.seat_models["worker"]
    prompts = [build_prompt_fn("solo", "solo", wrapper, instr, run.extra + compact_directive(stem, len(stems)), model) for stem in stems]
    with ThreadPoolExecutor(max_workers=len(stems)) as pool:
        try:
            futures = [pool.submit(run_seat_fn, run, stem, model, seat_dir, prompt, run.timeout)
                       for stem, prompt in zip(stems, prompts, strict=True)]
            for future in as_completed(futures):
                future.result()
        except BaseException:
            run.cancelled = True
            raise


def _falsify_and_repair(
    run: Any, wrapper: Path, seat_dir: Path, instr: str, run_seat_fn: Callable[..., dict[str, Any]],
    build_prompt_fn: Callable[..., str], extract_text_fn: Callable[[Path], str], exec_fn: SwarmExec,
) -> None:
    falsifier_dir = run.root / "seat-cwds" / "falsifier"
    timeout = min(falsify_loop.FALSIFIER_TIMEOUT_CAP, run.timeout)
    prompt = falsify_loop.falsifier_prompt(instr)
    run_seat_fn(run, "falsifier", run.seat_models["falsifier"], falsifier_dir, prompt, timeout, read_only=True)
    probes = falsify_loop.parse_probes(extract_text_fn(run.out_dir / "falsifier.stdout.log"))
    findings = falsify_loop.run_probes(probes, lambda code: exec_fn("python3", code))
    findings["probe_seat"] = "solo"
    text = json.dumps(findings, indent=2, sort_keys=True)
    (run.out_dir / "falsifier_findings.json").write_text(text, encoding="utf-8")
    if findings["probes_failed"] == 0 or run.cancelled:
        return
    failed = [f"fix failed probe: {row['name']}" for row in findings["probes"] if not row["passed"]]
    _checked(exec_fn, add_script(failed), "swarm queue add")
    extra = run.extra + compact_directive("swarm-fix", 1) + falsify_loop.fix_directive(probes, findings)
    model = run.seat_models["worker"]
    run_seat_fn(run, "swarm-fix", model, seat_dir, build_prompt_fn("solo", "solo", wrapper, instr, extra, model), run.timeout)


def run_mini_swarm(
    run: Any, wrapper: Path, seat_dir: Path, instr: str,
    run_seat_fn: Callable[..., dict[str, Any]], build_prompt_fn: Callable[..., str],
    extract_text_fn: Callable[[Path], str], *, falsify: bool, exec_fn: SwarmExec | None = None,
) -> dict[str, Any]:
    assert run.timeout > 0 and instr.strip() and run.seat_models["worker"]
    assert falsify == ("falsifier" in run.seat_models)
    execute = exec_fn or container_exec(run)
    stems = tuple(f"swarm-{index}" for index in range(1, WORKERS + 1))
    try:
        _checked(execute, install_script(sub_goals(instr)), "swarm queue install")
        _checked(execute, CLONE_SCRIPT, "shared checkout clone")
        _run_workers(run, wrapper, seat_dir, instr, run_seat_fn, build_prompt_fn, stems)
        _best_effort_copy(run, execute, SWARM_DIFF_SCRIPT, "swarm.diff")
        if falsify and not run.cancelled:
            _falsify_and_repair(run, wrapper, seat_dir, instr, run_seat_fn, build_prompt_fn, extract_text_fn, execute)
    finally:
        _best_effort_copy(run, execute, EVENTS_SCRIPT, "swarm_events.jsonl")
    return run.results


def _queue(qdir: Path, *args: str) -> tuple[int, dict[str, Any]]:
    done = subprocess.run([sys.executable, str(qdir / "swarm_q.py"), *args], capture_output=True, text=True,
                          timeout=DST_TIMEOUT_SEC, check=False)
    return done.returncode, json.loads(done.stdout)


def _events(path: Path) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert all(isinstance(row, dict) and row.get("op") for row in rows)
    return rows


def _dst_queue(root: Path, seed: int) -> None:
    rng = random.Random(seed)
    qdir = root / f"queue-{seed}"
    qdir.mkdir(parents=True, exist_ok=True)
    (qdir / "swarm_q.py").write_text(SWARM_QUEUE_SCRIPT, encoding="utf-8")
    count, extra = rng.randint(3, 8), rng.randint(1, 3)
    assert _queue(qdir, "init")[0] == 0 and _queue(qdir)[0] == 64 and _queue(qdir, "add", "  ")[0] == REJECT_RC
    for index in range(count):
        assert _queue(qdir, "add", f"goal {index}")[1]["id"] == index + 1
    argv = [[sys.executable, str(qdir / "swarm_q.py"), "claim", f"w{index}"] for index in range(count + extra)]
    procs = [subprocess.Popen(item, stdout=subprocess.PIPE, text=True) for item in argv]
    outs = [(proc.communicate(timeout=DST_TIMEOUT_SEC)[0], proc.returncode) for proc in procs]
    claimed = [json.loads(out)["id"] for out, rc in outs if rc == 0]
    assert sorted(claimed) == list(range(1, count + 1)), claimed
    assert sum(rc == EMPTY_RC for _, rc in outs) == extra
    owner = {json.loads(out)["id"]: json.loads(out)["worker"] for out, rc in outs if rc == 0}
    assert _queue(qdir, "claim", "intruder", "1")[0] == EMPTY_RC
    assert _queue(qdir, "done", "1", "intruder")[0] == REJECT_RC
    for item_id, worker in sorted(owner.items()):
        assert _queue(qdir, "done", str(item_id), worker)[0] == 0
    assert _queue(qdir, "done", "1", owner[1])[0] == REJECT_RC
    status = _queue(qdir, "status")[1]
    assert status["counts"] == {"open": 0, "claimed": 0, "done": count}
    rows = _events(qdir / "swarm_events.jsonl")
    ok_claims = [row["id"] for row in rows if row["op"] == "claim" and row["ok"]]
    assert sorted(ok_claims) == list(range(1, count + 1)) and len(rows) == 5 + 3 * count + extra


def _dst_resolve() -> None:
    runner = importlib.import_module(".runner", __package__)
    resolve = runner._resolve_seat_models
    args = (resolve, "w", "f")
    assert resolve_models("mini-swarm", [], *args) == {"solo": "w", "worker": "w"}
    assert resolve_models("mini-swarm", ["x"], *args) == {"solo": "x", "worker": "x"}
    assert resolve_models("mini-swarm-falsify", ["x"], *args) == {"solo": "x", "worker": "x", "falsifier": "f"}
    both = resolve_models("mini-swarm-falsify", ["worker=a", "falsifier=b"], *args)
    assert both == {"solo": "a", "worker": "a", "falsifier": "b"}
    for mode, specs in (("mini-swarm", ["falsifier=b"]), ("mini-swarm-falsify", ["writer=a"]), ("mini-swarm", ["=a"])):
        try:
            resolve_models(mode, specs, *args)
        except ValueError:
            continue
        raise AssertionError((mode, specs))
    expected = {"solo": runner.DEFAULT_MODEL, "worker": runner.DEFAULT_MODEL, "falsifier": runner.REVIEWER_MODEL}
    assert runner._mode_models("mini-swarm-falsify", ("solo",), []) == expected


def _dst_exec(qdir: Path, outcomes: list[int]) -> SwarmExec:
    outputs = iter(outcomes)

    def execute(program: str, payload: str) -> tuple[int, str]:
        if program == "python3":
            rc = next(outputs)
            return rc, "ok" if rc == 0 else f"Traceback: {payload[:40]}"
        if payload == CLONE_SCRIPT:
            return 0, '{"ok": true}'
        if payload == SWARM_DIFF_SCRIPT:
            return 0, "DIFF-SECRET +def hack()"
        local = payload.replace("/tmp/", f"{qdir}/").replace("python3 ", f"{shlex.quote(sys.executable)} ")
        done = subprocess.run(["sh"], input=local, capture_output=True, text=True, timeout=DST_TIMEOUT_SEC, check=False)
        return done.returncode, done.stdout

    return execute


def _dst_seats(run: Any, qdir: Path, outcomes: list[int], calls: list[tuple[str, str, bool]]) -> Callable[..., dict[str, Any]]:
    barrier = threading.Barrier(WORKERS, timeout=DST_TIMEOUT_SEC)
    lock = threading.Lock()

    def run_seat(target: Any, stem: str, model: str, seat_dir: Path, prompt: str, timeout: float, read_only: bool = False) -> dict[str, Any]:
        assert target is run and model and timeout > 0
        with lock:
            calls.append((stem, prompt, read_only))
        if stem == "falsifier":
            probes = [{"name": f"edge {index}", "code": f"assert solve({index}) == {index}"} for index in range(len(outcomes))]
            (run.out_dir / "falsifier.stdout.log").write_text(json.dumps({"probes": probes}), encoding="utf-8")
        else:
            if stem != "swarm-fix":
                barrier.wait()
            for _ in range(MAX_GOALS + falsify_loop.MAX_PROBES):
                rc, item = _queue(qdir, "claim", stem)
                if rc == EMPTY_RC:
                    break
                assert rc == 0 and _queue(qdir, "done", str(item["id"]), stem)[0] == 0
            (run.out_dir / f"{stem}.stdout.log").write_text(f"WORKER-CHAT-SECRET {stem}", encoding="utf-8")
        with lock:
            run.results[stem] = {"seat": stem}
        return run.results[stem]

    return run_seat


def _dst_check_prompts(spec_text: str, calls: list[tuple[str, str, bool]], falsify: bool, failed: int) -> None:
    stems = [stem for stem, _, _ in calls]
    workers = [f"swarm-{index}" for index in range(1, WORKERS + 1)]
    tail = (["falsifier"] + (["swarm-fix"] if failed else [])) if falsify else []
    assert sorted(stems[:WORKERS]) == workers and stems[WORKERS:] == tail, stems
    secrets = ("WORKER-CHAT-SECRET", "DIFF-SECRET", "def hack")
    for stem, prompt, read_only in calls:
        assert all(secret not in prompt for secret in secrets), stem
        others = [name for name in (*workers, "swarm-fix") if name != stem]
        assert all(name not in prompt for name in others), stem
        if stem == "falsifier":
            assert read_only and spec_text in prompt and QUEUE_PATH not in prompt and "swarm-" not in prompt
            continue
        assert not read_only and spec_text in prompt and f"MINI-SWARM WORKER `{stem}` (--compact)" in prompt
        assert len(prompt) <= len(spec_text) + MAX_COMPACT_CHARS + falsify_loop.MAX_DIRECTIVE_CHARS
        if stem != "swarm-fix":
            assert len(prompt) <= len(spec_text) + MAX_COMPACT_CHARS and falsify_loop.FIX_DIRECTIVE not in prompt
        else:
            assert falsify_loop.FIX_DIRECTIVE in prompt and "Traceback" in prompt


def _dst_swarm(root: Path, seed: int, falsify: bool, outcomes: list[int]) -> bool:
    rng = random.Random(seed)
    out_dir = root / f"swarm-seed-{seed}"
    qdir = out_dir / "container-tmp"
    qdir.mkdir(parents=True, exist_ok=True)
    roles = ("api", "store", "worker", "gateway")[: rng.randint(1, 4)]
    spec_text = "\n\n".join(f"## Role: {role}\n\nPUBLIC {role} contract seed {seed}" for role in roles)
    models = {"solo": "w", "worker": "w", **({"falsifier": "f"} if falsify else {})}
    run = SimpleNamespace(out_dir=out_dir, root=out_dir, seat_models=models, extra="", timeout=600.0, results={}, cancelled=False)
    calls: list[tuple[str, str, bool]] = []

    def build_prompt(seat: str, mode: str, wrapper: Path, instr: str, extra: str, model: str) -> str:
        assert seat == mode == "solo" and wrapper.name == "seat-sh" and model == "w"
        return f"{instr}\n{extra}"

    run_mini_swarm(run, out_dir / "seat-sh", out_dir, spec_text, _dst_seats(run, qdir, outcomes, calls), build_prompt,
                   lambda path: path.read_text(encoding="utf-8"), falsify=falsify, exec_fn=_dst_exec(qdir, outcomes))
    failed = sum(rc != 0 for rc in outcomes) if falsify else 0
    _dst_check_prompts(spec_text, calls, falsify, failed)
    goals = len(roles) + 1 + failed
    rows = _events(out_dir / "swarm_events.jsonl")
    ok_claims = [row["id"] for row in rows if row["op"] == "claim" and row["ok"]]
    ok_done = [row["id"] for row in rows if row["op"] == "done" and row["ok"]]
    assert sorted(ok_claims) == sorted(ok_done) == list(range(1, goals + 1)), (ok_claims, ok_done)
    assert (out_dir / "swarm.diff").read_text(encoding="utf-8").startswith("DIFF-SECRET")
    findings_path = out_dir / "falsifier_findings.json"
    assert findings_path.is_file() == falsify
    if falsify:
        findings = json.loads(findings_path.read_text(encoding="utf-8"))
        assert findings["probes_total"] == len(outcomes) and findings["probes_failed"] == failed
    return bool(failed)


def run_dst(root: Path) -> None:
    assert isinstance(root, Path) and "/tmp/" not in SWARM_QUEUE_SCRIPT
    root.mkdir(parents=True, exist_ok=True)
    for seed in (4000, 4001):
        _dst_queue(root, seed)
    _dst_resolve()
    assert sub_goals("plain text spec") == [*FALLBACK_GOALS, FINAL_GOAL]
    assert _dst_swarm(root, 5000, False, [1, 1, 1]) is False
    assert _dst_swarm(root, 5001, True, [0, 0, 0]) is False
    assert _dst_swarm(root, 5002, True, [1, 0, 124, 0]) is True
    assert _dst_swarm(root, 5003, True, []) is False
    for seed in range(5100, 5106):
        rng = random.Random(seed)
        outcomes = [rng.choice((0, 0, 1, 124)) for _ in range(rng.randint(falsify_loop.MIN_PROBES, falsify_loop.MAX_PROBES))]
        _dst_swarm(root, seed, rng.random() < 0.8, outcomes)
