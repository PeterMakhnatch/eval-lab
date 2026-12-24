import contextlib
import io
import json
import random
import tempfile
from collections import Counter
from pathlib import Path

from midgame import export, table
from midgame._sim_fakes import Result, patched

FAULTS = {
    "timeout": "AgentTimeoutError",
    "exception": "RuntimeError",
    "disk": None,
    "no result": None,
    "half result": None,
    "no reward": None,
}
KINDS = ("pass", "fail", *FAULTS, "absent")
AGENTS = {
    "keep": {"name": None, "kwargs": {"resume": "keep"}},
    "clear": {"name": None, "kwargs": {}},
    "as it is": {"name": "nop", "kwargs": {}},
}
SAMPLES = 9
CALLS, TOKENS = 4, (1000, 500, 90)


def put_trial(home: Path, name: str, state: str, move: str, kind: str, run: int) -> None:
    folder = home / "jobs" / name / f"{state}__{move[:2]}{run:05d}"
    (folder / "agent").mkdir(parents=True)
    (folder / "verifier").mkdir()
    config = {"task": {"path": str(home / "states" / state)}, "agent": AGENTS[move]}
    (folder / "config.json").write_text(json.dumps(config))
    call = {"message": "m", "input_tokens": 1000, "cached_tokens": 500, "output_tokens": 90}
    record = {"outcome": "done", "steps": [], "calls": [call] * CALLS}
    (folder / "agent" / "midgame-record.json").write_text(json.dumps(record))
    log = "tar: No space left on device" if kind == "disk" else "1 failed"
    (folder / "verifier" / "test-stdout.txt").write_text(log)
    names = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
    error = FAULTS.get(kind)
    rewards = {} if kind == "no reward" else {"reward": float(kind == "pass")}
    result = {
        "config": config,
        "started_at": "2026-12-24T03:00:00+00:00",
        "exception_info": {"exception_type": error} if error else None,
        "verifier_result": {"rewards": rewards},
        "agent_result": dict(zip(names, TOKENS, strict=True)),
    }
    text = json.dumps(result)
    if kind != "no result":
        (folder / "result.json").write_text(text[:40] if kind == "half result" else text)


def shown(folder: Path) -> tuple[dict[tuple[str, str], tuple[int, int, int]], list[str]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        table.main([str(folder)])
    cells, means = {}, []
    for line in out.getvalue().splitlines()[1:]:
        counts = line[53:].split("/")
        lost = counts[1].split()
        cells[line[:44].strip(), line[45:53].strip()] = (int(counts[0]), int(lost[0]), int(lost[1]))
        means.append(" ".join(lost[2:]))
    return cells, means


def table_world(result: Result) -> None:
    rng = random.Random(f"midgame-hand-table/{result.seed}")
    states = ["alpha-abc1234-s3", "beta-abc1234-s2"]
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        home, name = Path(raw).resolve(), "st-a"
        job = {
            "job_name": name,
            "jobs_dir": str(home / "jobs"),
            "n_samples": SAMPLES,
            "agents": [*AGENTS.values()],
            "tasks": [{"path": str(home / "states" / state)} for state in states],
        }
        whole, part = {}, {}
        for state in states:
            for move in AGENTS:
                kinds = [*KINDS, *rng.choices(KINDS, k=SAMPLES - len(KINDS))]
                rng.shuffle(kinds)
                for run, kind in enumerate(kinds):
                    if kind != "absent":
                        put_trial(home, name, state, move, kind, run)
                count = Counter(kinds)
                graded = count["pass"] + count["fail"]
                whole[state, move] = (count["pass"], graded, SAMPLES - graded)
                part[state, move] = (count["pass"], graded, SAMPLES - graded - count["absent"])
        good = shown(home / "jobs" / name)[0] == part
        result.require("table", "a_folder_without_a_job_file", good, (part,))
        (home / f"{name}.json").write_text(json.dumps(job))
        found, means = shown(home / "jobs" / name)
        result.require("table", "a_lost_run_is_no_failure", found == whole, (found, whole))
        cost = {"4.0 1000 90", "4.0 0 0"}
        result.require("table", "the_means_are_of_graded_runs", set(means) == cost, means)
    result.scenarios += 2


def grades_all(_result: object, _record: object, _move: str, _disk: bool, _broken: bool) -> None:
    return None


def table_cases(result: Result) -> None:
    planted = Result(result.seed)
    with patched((export, "why_unmeasured", grades_all)):
        table_world(planted)
    seen = {violation.invariant for violation in planted.violations}
    good = {"a_lost_run_is_no_failure", "a_folder_without_a_job_file"} <= seen
    result.require("table.planted", "a_planted_bug_is_caught", good, seen)
