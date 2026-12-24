import contextlib
import io
import json
import random
import tempfile
from pathlib import Path

from midgame import export, table
from midgame._sim_fakes import Result, patched

FAULTS = {
    "timeout": "AgentTimeoutError",
    "exception": "RuntimeError",
    "disk": "OSError",
    "verifier words": None,
    "no result": None,
    "half result": None,
    "no reward": None,
}
KINDS = ("pass", "fail", "words", *FAULTS, "absent")
AGENTS = {
    "keep": {"name": None, "kwargs": {"resume": "keep"}},
    "clear": {"name": None, "kwargs": {}},
    "as it is": {"name": "nop", "kwargs": {}},
}
SAMPLES = 14
CALLS, TOKENS = 4, (1000, 500, 90)
Cost = tuple[int, tuple[int, int, int]] | None
REAL_MEAN = table.mean
PLAIN_COST: Cost = (CALLS, TOKENS)


def put_trial(
    home: Path, name: str, state: str, move: str, kind: str, run: int, cost: Cost = PLAIN_COST
) -> None:
    folder = home / "jobs" / name / f"{state}__{move[:2]}{run:05d}"
    (folder / "agent").mkdir(parents=True)
    (folder / "verifier").mkdir()
    config = {"task": {"path": str(home / "states" / state)}, "agent": AGENTS[move]}
    (folder / "config.json").write_text(json.dumps(config))
    call = {"message": "m", "input_tokens": 1000, "cached_tokens": 500, "output_tokens": 90}
    seen = "tar: No space left on device" if kind == "words" else "ok"
    record = {"outcome": "done", "steps": [{"observation": seen}]} | (
        {"calls": [call] * cost[0]} if cost else {}
    )
    (folder / "agent" / "midgame-record.json").write_text(json.dumps(record))
    log = "tar: No space left on device" if kind == "verifier words" else "1 failed"
    (folder / "verifier" / "test-stdout.txt").write_text(log)
    names = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
    error, told = FAULTS.get(kind), "no space left on device" if kind == "disk" else "stopped"
    rewards = {} if kind == "no reward" else {"reward": float(kind == "pass")}
    result = {
        "config": config,
        "started_at": "2026-12-24T03:00:00+00:00",
        "exception_info": {"exception_type": error, "exception_message": told} if error else None,
        "verifier_result": {"rewards": rewards},
        "agent_result": dict(zip(names, cost[1], strict=True)) if cost else None,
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


def cost_of(rng: random.Random, state: str, move: str) -> Cost:
    if state.startswith("gamma") and move != "keep":
        return None
    if move == "clear" and rng.random() < 0.3:
        return None
    return rng.randint(1, 9), (rng.randint(1000, 90_000), 500, rng.randint(10, 900))


def means_of(costs: list[Cost], move: str) -> str:
    known = [(cost[0], cost[1][0], cost[1][2]) for cost in costs if cost is not None]
    texts = [table.UNAVAILABLE] * 3
    if known:
        calls, taken, given = (sum(column) / len(known) for column in zip(*known, strict=True))
        texts = [f"{calls:.1f}", f"{taken:.0f}", f"{given:.0f}"]
    return " ".join([texts[0], "0", "0"] if move == "as it is" and costs else texts)


def fill(rng: random.Random, home: Path, name: str, states: list[str]) -> tuple[dict, dict, dict]:
    whole, part, means = {}, {}, {}
    for state in states:
        for move in AGENTS:
            likely = [rng.randint(0, 5) for _ in KINDS]
            likely[0] += 1
            kinds = ["pass", *rng.choices(KINDS, weights=likely, k=SAMPLES - 1)]
            rng.shuffle(kinds)
            graded: list[Cost] = []
            for run, kind in enumerate(kinds):
                cost = cost_of(rng, state, move)
                if kind != "absent":
                    put_trial(home, name, state, move, kind, run, cost)
                graded += [cost] if kind in ("pass", "fail", "words") else []
            passed, lost = kinds.count("pass"), SAMPLES - len(graded)
            whole[state, move] = (passed, len(graded), lost)
            part[state, move] = (passed, len(graded), lost - kinds.count("absent"))
            means[state, move] = means_of(graded, move)
    return whole, part, means


def table_world(result: Result) -> None:
    rng = random.Random(f"midgame-hand-table/{result.seed}")
    states = ["alpha-abc1234-s3", "beta-abc1234-s2", "gamma-abc1234-s4"]
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        home, name = Path(raw).resolve(), "st-a"
        job = {
            "job_name": name,
            "jobs_dir": str(home / "jobs"),
            "n_samples": SAMPLES,
            "agents": [*AGENTS.values()],
            "tasks": [{"path": str(home / "states" / state)} for state in states],
        }
        (home / "runner").mkdir()
        (home / "runner" / "disk.log").write_text("t st-a 9000\nt st-b 1\n")
        whole, part, wanted = fill(rng, home, name, states)
        result.require("table", "the_cells_differ", len(set(whole.values())) > 2, whole)
        found, means = shown(home / "jobs" / name)
        good = found == part and dict(zip(found, means, strict=True)) == wanted
        result.require("table", "a_folder_without_a_job_file", good, (part,))
        (home / f"{name}.json").write_text(json.dumps(job))
        found, means = shown(home / "jobs" / name)
        result.require("table", "a_lost_run_is_no_failure", found == whole, (found, whole))
        good = dict(zip(found, means, strict=True)) == wanted
        result.require("table", "the_means_are_of_graded_runs", good, (means, wanted))
        for place, given in (("jobs", name), ("jobs/st-a", "."), ("jobs/st-a", "../st-a")):
            with contextlib.chdir(home / place):
                near = shown(Path(given))
            good = near == (found, means) and near[0] == whole
            result.require("table", "a_relative_folder_is_the_same_job", good, (given, near[0]))
        latest = home / "work" / "latest"
        latest.parent.mkdir()
        latest.symlink_to(home / "jobs" / name)
        near = shown(latest)
        good = near == (found, means) and near[0] == whole
        result.require("table", "a_link_is_the_same_job", good, near[0])
        (home / "jobs").rename(home / "work" / "disk")
        (home / "jobs").symlink_to(home / "work" / "disk")
        near = shown(home / "jobs" / name)
        good = near == (found, means) and near[0] == whole
        result.require("table", "a_link_is_the_same_job", good, near[0])
    result.scenarios += 7


def grades_all(_result: object, _record: object, _move: str, _disk: bool, *_rest: object) -> None:
    return None


def mean_of_all(rows: list[dict], key: str) -> str:
    return REAL_MEAN([{**row, key: row[key] or 0} for row in rows], key)


def mean_of_the_first(rows: list[dict], key: str) -> str:
    return REAL_MEAN(rows[:1], key)


def table_cases(result: Result) -> None:
    means = "the_means_are_of_graded_runs"
    bugs = (
        ((export, "why_unmeasured", grades_all), "a_lost_run_is_no_failure"),
        ((export, "why_unmeasured", grades_all), "a_folder_without_a_job_file"),
        ((table, "mean", mean_of_all), means),
        ((table, "mean", mean_of_the_first), means),
        ((table.os.path, "abspath", str), "a_relative_folder_is_the_same_job"),
        ((table, "folder_of", Path.absolute), "a_link_is_the_same_job"),
        ((table, "folder_of", Path.resolve), "a_link_is_the_same_job"),
    )
    for bug, wanted in bugs:
        planted = Result(result.seed)
        with patched(bug), contextlib.suppress(ValueError):
            table_world(planted)
        seen = {violation.invariant for violation in planted.violations}
        result.require("table.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))
