import json
import math
import statistics
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

WAVE_SIZE = 4
RUNS_PER_TASK = 8
PASSES_MIN, PASSES_MAX = 2, 6
LONG_COMMANDS, LONG_RUNS_MIN = 6, 4
IN_BAND_ENOUGH, IN_BAND_GO = 8, 5
TASKS_MAX = 100
DISK_SIGNS = (
    "no space left on device",
    "enospc",
    "not enough free space",
    "don't have enough free space",
    "invalid signature was encountered",
    "disk quota exceeded",
)
NOT_STARTED = "verifier_not_started"
REASONS = ("disk", "missing", "exception", "reward_invalid", "no_reward", NOT_STARTED)
ROW_KEYS = (
    *("wave", "task", "trial", "job", "attempt", "started_utc", "start_hour_et", "reward"),
    *("outcome", "commands", "input_tokens", "cache_tokens", "output_tokens", "quota_used"),
    *("exception_type", "unmeasured_reason", "graded"),
)


@dataclass(frozen=True)
class Job:
    name: str
    wave: int
    attempt: int
    tasks: tuple[str, ...]
    samples: int


@dataclass(frozen=True)
class Verdict:
    task: str
    graded: int
    passes: int
    long_runs: int
    median: float | None
    label: str


def dig(value: Any, *keys: str) -> Any:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def number(value: Any) -> float | int | None:
    usable = isinstance(value, int | float) and not isinstance(value, bool)
    return value if usable and math.isfinite(value) else None


def text_of(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def moment(text: Any) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        found = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError:
        return None
    return found.astimezone(UTC) if found.tzinfo else found.replace(tzinfo=UTC)


def parse(text: str | None) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def has_disk_sign(record_text: str | None, *verifier_texts: str | None) -> bool:
    record = parse(record_text)
    steps = dig(record, "steps")
    if isinstance(steps, list):
        seen = [str(dig(step, "observation") or "") for step in steps]
    else:
        seen = [record_text or ""]
    texts = [text.lower() for text in (*seen, *verifier_texts) if text]
    return any(sign in text for text in texts for sign in DISK_SIGNS)


def reason_of(result: Any, disk: bool) -> str | None:
    if disk:
        return "disk"
    if not isinstance(result, dict):
        return "missing"
    if result.get("exception_info") is not None:
        return "exception"
    if result.get("reward_valid") is False:
        return "reward_invalid"
    reward = number(dig(result, "verifier_result", "rewards", "reward"))
    return "no_reward" if reward is None else None


def judge(task: str, rows: list[dict]) -> Verdict:
    mine = [row for row in rows if row["task"] == task]
    graded = [row for row in mine if row["graded"]]
    assert len(graded) <= RUNS_PER_TASK, f"{task} has too many graded runs"
    passes = sum(row["reward"] == 1 for row in graded)
    counts = [row["commands"] for row in graded if row["commands"] is not None]
    long_runs = sum(count >= LONG_COMMANDS for count in counts)
    if not mine:
        label = "not run"
    elif len(graded) < RUNS_PER_TASK:
        label = "unmeasured" if any(row["attempt"] == 2 for row in mine) else "retry"
    else:
        inside = PASSES_MIN <= passes <= PASSES_MAX and long_runs >= LONG_RUNS_MIN
        label = "in band" if inside else "out"
    middle = statistics.median(counts) if counts else None
    return Verdict(task, len(graded), passes, long_runs, middle, label)


def band_limits(design: dict | None) -> tuple[int, int]:
    return (design["tasks"], design["tasks"]) if design else (IN_BAND_ENOUGH, IN_BAND_GO)


def next_job(tasks: tuple[str, ...], rows: list[dict], enough: int = IN_BAND_ENOUGH) -> Job | None:
    in_band = 0
    for start in range(0, len(tasks), WAVE_SIZE):
        wave, group = start // WAVE_SIZE + 1, tasks[start : start + WAVE_SIZE]
        verdicts = [judge(task, rows) for task in group]
        fresh = [verdict.label == "not run" for verdict in verdicts]
        if any(fresh):
            assert all(fresh), f"wave {wave} is only partly in the ledger"
            name = f"screen-w{wave:02d}-a1"
            return None if in_band >= enough else Job(name, wave, 1, group, RUNS_PER_TASK)
        missing = {
            verdict.task: RUNS_PER_TASK - verdict.graded
            for verdict in verdicts
            if verdict.label == "retry"
        }
        if missing:
            samples = min(missing.values())
            chosen = tuple(task for task, count in missing.items() if count == samples)
            return Job(f"screen-w{wave:02d}-a2-n{samples}", wave, 2, chosen, samples)
        in_band += sum(verdict.label == "in band" for verdict in verdicts)
    return None


def check_rows(rows: list[dict]) -> None:
    seen = set()
    for row in rows:
        place, reason = f"{row['job']}/{row['trial']}", row["unmeasured_reason"]
        if row["trial"] is not None and place in seen:
            raise ValueError(f"the run {place} is listed twice")
        seen.add(place)
        if row["graded"] != (reason is None) or reason not in (None, *REASONS):
            raise ValueError(f"the run {place} has a grade that its reason does not allow")
        if row["graded"] and row["exception_type"] is not None:
            raise ValueError(f"the run {place} is graded and has an exception")
        if row["graded"] and number(row["reward"]) is None:
            raise ValueError(f"the run {place} is graded without a reward")


def read_screen(allowlist: str, ledger: str) -> tuple[tuple[str, ...], list[dict]]:
    listing = parse(allowlist)
    order = dig(listing, "screen_order")
    if not isinstance(order, list) or not 0 < len(order) <= TASKS_MAX:
        raise ValueError("the allowlist has no usable screen_order")
    if len(set(order)) != len(order) or dig(listing, "waves_of") != WAVE_SIZE:
        raise ValueError(f"the allowlist repeats a task or has other waves than {WAVE_SIZE}")
    rows = [parse(line) for line in ledger.splitlines()]
    for row in rows:
        if not isinstance(row, dict) or tuple(row) != ROW_KEYS or row["task"] not in order:
            raise ValueError("the screen ledger has a line that the screen tool did not write")
    check_rows(rows)
    return tuple(order), rows


def in_band(tasks: tuple[str, ...], rows: list[dict]) -> list[str]:
    return [task for task in tasks if judge(task, rows).label == "in band"]
