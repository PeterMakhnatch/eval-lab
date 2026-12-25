import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from midgame.disk import DiskRule, is_disk
from midgame.play import RECORD_FILE
from midgame.runs import NOT_STARTED, dig, has_disk_sign, moment, number, reason_of, text_of
from midgame.screen_sign import OUTPUT_LOG, VERIFIER_LOGS, has_sign

TRIALS_MAX = 5000
TOKEN_PROBLEM = "the restored chat has"
AS_IT_IS = "as it is"
CALL_COUNTS = ("input_tokens", "cached_tokens", "output_tokens")
RESULT_COUNTS = ("n_input_tokens", "n_cache_tokens", "n_output_tokens")
OUTCOMES, MODES = ("good", "bad", "unknown"), ("total", "first_request")
CHECK_KEY = "token_check"
PRIVATE = (
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
    re.compile(r"[/\\](?:Users|home|root)(?![A-Za-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])(?:sk|pk|rk|hf)[-_][A-Za-z0-9_-]{8,}"),
    re.compile(r"(?:sk|pk|rk|hf)-[A-Za-z0-9]{20,}"),
    re.compile(r"(?:sk|pk|rk|hf)_[A-Za-z0-9][A-Za-z0-9_-]{7,}"),
    re.compile(r"(?:gh[pousr]_|github_pat_|xox[a-z]-|glpat-)[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?:AKIA|ASIA|AIza)[A-Za-z0-9_-]{12,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}"),
    re.compile(r"[A-Za-z0-9+/_]{40,}"),
)
EXCEPTION_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,79}")


@dataclass(frozen=True)
class Run:
    path: Path | None
    row: dict
    record: Any
    disk_words: bool = False


def read_file(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def scan(folder: Path) -> list[Path]:
    try:
        with os.scandir(folder) as entries:
            return sorted(folder / entry.name for entry in entries)
    except FileNotFoundError:
        return []


def read_log(path: Path) -> str | None:
    data = read_file(path)
    return None if data is None else data.decode("utf-8", errors="replace")


def read_json(path: Path) -> tuple[Any, bool, str | None]:
    data = read_file(path)
    if data is None:
        return None, False, None
    try:
        text = data.decode("utf-8")
        return json.loads(text), False, text
    except ValueError:
        place = "/".join(path.parts[-3:])
        print(f"{place} cannot be decoded: the run is unmeasured (missing)", file=sys.stderr)
        return None, True, data.decode("utf-8", errors="replace")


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


def count_of(value: Any) -> int | None:
    found = number(value)
    return int(found) if found is not None and found >= 0 and found == int(found) else None


def bad_usage(result: Any, record: Any) -> bool:
    calls = dig(record, "calls")
    values = [
        call[name]
        for call in (calls if isinstance(calls, list) else [])
        for name in CALL_COUNTS
        if isinstance(call, dict) and name in call
    ]
    told = [number(dig(result, "agent_result", key)) for key in RESULT_COUNTS]
    values += [value for value in told if value is not None]
    return any(count_of(value) is None for value in values)


def spent_tokens(result: Any, record: Any) -> list[int | None]:
    names, keys = CALL_COUNTS, RESULT_COUNTS
    if bad_usage(result, record):
        return [None] * len(names)
    told = [number(dig(result, "agent_result", key)) for key in keys]
    known = [int(value) for value in told if value is not None]
    calls = dig(record, "calls")
    if len(known) == len(keys):
        return [*known]
    counts = [
        [number(dig(call, name)) for name in names]
        for call in (calls if isinstance(calls, list) else [])
    ]
    if not counts or any(None in row for row in counts):
        return [None] * len(names)
    return [sum(int(value or 0) for value in column) for column in zip(*counts, strict=True)]


def first_count(record: Any) -> int | None:
    calls = dig(record, "calls")
    count = number(dig(calls[0], "input_tokens")) if isinstance(calls, list) and calls else None
    return int(count) if count is not None and count > 0 else None


def checked_count(record: Any) -> int | None:
    check = dig(record, "token_check")
    known = dig(check, "outcome") in ("good", "bad")
    count = number(dig(check, "seen")) if known else None
    return int(count) if count is not None and count > 0 else None


def why_unmeasured(
    result: Any, record: Any, move: str, disk: bool, broken: bool, checked: bool = False
) -> str | None:
    if broken and not disk:
        return "missing"
    reason, count = reason_of(result, disk), checked_count if checked else first_count
    return "missing" if reason is None and move == "keep" and count(record) is None else reason


def told_check(record: Any, checked: bool) -> dict:
    check = dig(record, CHECK_KEY)
    if check is None and not checked:
        return {}
    outcome, mode = dig(check, "outcome"), dig(check, "mode")
    known = {"outcome": outcome if outcome in OUTCOMES else None}
    return {CHECK_KEY: known | {"mode": mode if mode in MODES else None}}


def checks_first(agent: Any) -> bool:
    return dig(agent, "kwargs", "first_request_check") is True


def read_run(
    job: str,
    attempt: int,
    folder: Path | None,
    state: str,
    move: str,
    *,
    broken: bool = False,
    sign: str | None = None,
    checked: bool = False,
    rule: DiskRule | None = None,
) -> Run:
    result = record = None
    disk, started, words = False, True, False
    if folder is not None:
        result, bad, _ = read_json(folder / "result.json")
        record, cut, notes = read_json(folder / "agent" / RECORD_FILE)
        logs = {log: read_log(folder / "verifier" / log) for log in VERIFIER_LOGS}
        texts = (notes, *logs.values())
        disk, words = is_disk(rule or DiskRule(), result, *texts), has_disk_sign(*texts)
        broken = broken or bad or cut
        started = has_sign(logs[OUTPUT_LOG], sign)
    reason = why_unmeasured(result, record, move, disk, broken, checked)
    reason = NOT_STARTED if reason is None and not started else reason
    when, steps = moment(dig(result, "started_at")), dig(record, "steps")
    calls = dig(record, "calls")
    message = str(dig(result, "exception_info", "exception_message") or "")
    spent = spent_tokens(result, record) if move != AS_IT_IS else [0, 0, 0]
    failed = dig(result, "exception_info") is not None
    kind = text_of(dig(result, "exception_info", "exception_type")) or "unnamed"
    row = {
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
        "first_input_tokens": (
            checked_count(record) if checked and move == "keep" else first_count(record)
        ),
        "input_tokens": spent[0],
        "cache_tokens": spent[1],
        "output_tokens": spent[2],
    }
    row |= told_check(record, checked and move == "keep")
    return Run(folder, row, record, words and reason is None)


def expected_cells(job: dict) -> dict[tuple[str, str], int]:
    cells: dict[tuple[str, str], int] = defaultdict(int)
    for task in job["tasks"]:
        for agent in job["agents"]:
            state = Path(task["path"]).name
            cells[state, move_of(state, agent)] += job["n_samples"]
    return cells


def trial_config(trial: Path) -> tuple[Any, bool]:
    config, bad, _ = read_json(trial / "config.json")
    return (dig(read_json(trial / "result.json")[0], "config") if config is None else config), bad


def job_runs(path: Path, sign: str | None = None, rule: DiskRule | None = None) -> list[Run]:
    job = json.loads(path.read_text(encoding="utf-8"))
    name, folder = job["job_name"], Path(job["jobs_dir"]) / job["job_name"]
    attempt, cells = 2 if "-again-" in name else 1, expected_cells(job)
    found: dict[tuple[str, str], list[Run]] = {cell: [] for cell in cells}
    paths = {Path(task["path"]).resolve() for task in job["tasks"]}
    folders = [entry for entry in scan(folder) if entry.is_dir() and not entry.is_symlink()]
    assert len(folders) <= TRIALS_MAX
    for trial in folders:
        config, bad = trial_config(trial)
        place = text_of(dig(config, "task", "path"))
        if place is None:
            print(f"{name}/{trial.name}: no readable config, counted as missing", file=sys.stderr)
            continue
        state = Path(place).name
        cell = (state, move_of(state, dig(config, "agent")))
        if cell not in found or Path(place).resolve() not in paths:
            raise ValueError(f"{name}/{trial.name} belongs to no run of the job file")
        checked = checks_first(dig(config, "agent"))
        run = read_run(
            name, attempt, trial, *cell, broken=bad, sign=sign, checked=checked, rule=rule
        )
        found[cell].append(run)
    everything = []
    for cell, runs in found.items():
        if len(runs) > cells[cell]:
            raise ValueError(f"{name} has {len(runs)} runs of {cell}, not {cells[cell]}")
        everything += runs
        everything += [read_run(name, attempt, None, *cell) for _ in range(cells[cell] - len(runs))]
    assert len(everything) == sum(cells.values())
    return everything


def job_rows(path: Path, sign: str | None = None, rule: DiskRule | None = None) -> list[dict]:
    return [run.row for run in job_runs(path, sign, rule)]


def job_ended(path: Path) -> bool:
    job = json.loads(path.read_text(encoding="utf-8"))
    result, _, _ = read_json(Path(job["jobs_dir"]) / job["job_name"] / "result.json")
    return moment(dig(result, "finished_at")) is not None
