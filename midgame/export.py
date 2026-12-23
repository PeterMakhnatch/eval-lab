import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

from midgame.play import RECORD_FILE
from midgame.runs import dig, has_disk_sign, moment, number, parse, reason_of, text_of

TRIALS_MAX = 5000
TOKEN_PROBLEM = "the restored chat has"
AS_IT_IS = "as it is"
PRIVATE = (
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
    re.compile(r"[/\\](?:Users|home|root)(?![A-Za-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])(?:sk|pk|rk|hf)[-_][A-Za-z0-9_-]{8,}"),
    re.compile(r"(?:sk|pk|rk|hf)[-_][A-Za-z0-9]{20,}"),
    re.compile(r"(?:gh[pousr]_|github_pat_|xox[a-z]-|glpat-)[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?:AKIA|ASIA|AIza)[A-Za-z0-9_-]{12,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}"),
    re.compile(r"[A-Za-z0-9+/_]{40,}"),
)
EXCEPTION_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,79}")
VERIFIER_LOGS = ("test-stdout.txt", "test-stderr.txt")


def read_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        place = "/".join(path.parts[-3:])
        print(f"{place} is not readable: {type(error).__name__}", file=sys.stderr)
        return None


def refuse_private(text: str, names: tuple[str, ...]) -> None:
    for pattern in PRIVATE:
        if pattern.search(text):
            raise ValueError(f"private text in the export, pattern {pattern.pattern[:24]!r}")
    for name in names:
        whole = rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])"
        if len(name) >= 3 and re.search(whole, text, re.IGNORECASE):
            raise ValueError("private text in the export: a user name")


def refuse_free_text(rows: list[dict]) -> None:
    for row in rows:
        kind = row["exception_type"]
        if kind is not None and not EXCEPTION_TYPE.fullmatch(kind):
            raise ValueError(f"{row['job']}/{row['trial']}: the exception type is not a plain name")


def move_of(state: str, agent: Any) -> str:
    if dig(agent, "name") == "nop":
        return AS_IT_IS
    if "record_one" in (dig(agent, "kwargs") or {}):
        return "pool"
    if state.endswith("-s0"):
        return "restart"
    return "keep" if dig(agent, "kwargs", "resume") else "clear"


def spent_tokens(result: Any, record: Any) -> list[int | None]:
    names = ("input_tokens", "cached_tokens", "output_tokens")
    keys = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
    told = [number(dig(result, "agent_result", key)) for key in keys]
    calls = dig(record, "calls")
    if None not in told or not isinstance(calls, list):
        return [None if value is None else int(value) for value in told]
    return [sum(int(number(dig(call, name)) or 0) for call in calls) for name in names]


def run_row(job: str, attempt: int, folder: Path | None, state: str, move: str) -> dict:
    result = record = None
    disk = False
    if folder is not None:
        notes = read_text(folder / "agent" / RECORD_FILE)
        result, record = parse(read_text(folder / "result.json")), parse(notes)
        disk = has_disk_sign(
            notes, *(read_text(folder / "verifier" / log) for log in VERIFIER_LOGS)
        )
    reason = reason_of(result, disk)
    when, steps = moment(dig(result, "started_at")), dig(record, "steps")
    calls = dig(record, "calls")
    message = str(dig(result, "exception_info", "exception_message") or "")
    spent = spent_tokens(result, record) if move != AS_IT_IS or folder is None else [0, 0, 0]
    failed = dig(result, "exception_info") is not None
    kind = text_of(dig(result, "exception_info", "exception_type")) or "unnamed"
    return {
        "job": job,
        "attempt": attempt,
        "trial": None if folder is None else folder.name,
        "task": state if move == "pool" else state.rsplit("-", 2)[0],
        "state": state,
        "move": move,
        "reward": number(dig(result, "verifier_result", "rewards", "reward")),
        "graded": reason is None,
        "unmeasured_reason": reason,
        "exception_type": kind if failed else None,
        "token_check_failed": TOKEN_PROBLEM in message,
        "started_utc": when.isoformat() if when else None,
        "commands": len(steps) if isinstance(steps, list) else None,
        "replies": len(calls) if isinstance(calls, list) else None,
        "first_input_tokens": number(dig(calls[0], "input_tokens"))
        if isinstance(calls, list) and calls
        else None,
        "input_tokens": spent[0],
        "cache_tokens": spent[1],
        "output_tokens": spent[2],
    }


def expected_cells(job: dict) -> dict[tuple[str, str], int]:
    cells: dict[tuple[str, str], int] = defaultdict(int)
    for task in job["tasks"]:
        for agent in job["agents"]:
            state = Path(task["path"]).name
            cells[state, move_of(state, agent)] += job["n_samples"]
    return cells


def job_rows(path: Path) -> list[dict]:
    job = json.loads(path.read_text(encoding="utf-8"))
    name, folder = job["job_name"], Path(job["jobs_dir"]) / job["job_name"]
    attempt, cells = 2 if "-again-" in name else 1, expected_cells(job)
    found: dict[tuple[str, str], list[dict]] = {cell: [] for cell in cells}
    paths = {Path(task["path"]).resolve() for task in job["tasks"]}
    entries = sorted(folder.iterdir()) if folder.is_dir() else []
    folders = [entry for entry in entries if entry.is_dir() and not entry.is_symlink()]
    assert len(folders) <= TRIALS_MAX
    for trial in folders:
        config = parse(read_text(trial / "config.json"))
        if config is None:
            config = dig(parse(read_text(trial / "result.json")), "config")
        place = text_of(dig(config, "task", "path"))
        if place is None:
            print(f"{name}/{trial.name}: no readable config, counted as missing", file=sys.stderr)
            continue
        state = Path(place).name
        cell = (state, move_of(state, dig(config, "agent")))
        if cell not in found or Path(place).resolve() not in paths:
            raise ValueError(f"{name}/{trial.name} belongs to no run of the job file")
        found[cell].append(run_row(name, attempt, trial, *cell))
    rows = []
    for cell, runs in found.items():
        if len(runs) > cells[cell]:
            raise ValueError(f"{name} has {len(runs)} runs of {cell}, not {cells[cell]}")
        rows += runs
        rows += [run_row(name, attempt, None, *cell) for _ in range(cells[cell] - len(runs))]
    assert len(rows) == sum(cells.values())
    return rows


def job_ended(path: Path) -> bool:
    job = json.loads(path.read_text(encoding="utf-8"))
    result = parse(read_text(Path(job["jobs_dir"]) / job["job_name"] / "result.json"))
    return moment(dig(result, "finished_at")) is not None
