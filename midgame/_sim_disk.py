import contextlib
import io
import json
import tempfile
from pathlib import Path
from typing import Any

from midgame import disk, export, runs, screen_rows
from midgame._sim_fakes import Result, patched
from midgame._sim_table import AGENTS, shown
from midgame.desk import Desk
from midgame.disk import DiskRule
from midgame.runs import Job, judge, next_job
from midgame.screen_rows import harvest
from midgame.screen_server import Places, Server

SIGN = "Test session starts"
TASK, OTHERS = "pack-a", ("pack-b", "pack-c", "pack-d")
STATE = "alpha-abc1234-s3"
PLACES = ("agent", "verifier", "verifier error", "agent, cut record")
FROZEN = "research/experiments/midgame-supervisor-test/allowlist.json"
RUNS = 8


def put_run(folder: Path, word: str, place: str, reward: float, error: str = "") -> None:
    (folder / "agent").mkdir(parents=True)
    (folder / "verifier").mkdir()
    record = json.dumps({"outcome": "cap", "steps": [step(word if "agent" in place else "")] * 7})
    text = record[:-9] if "cut" in place else record
    (folder / "agent" / "midgame-record.json").write_text(text)
    out = f"== {SIGN} ==\n1 failed\n{word if place == 'verifier' else ''}"
    (folder / "verifier" / "test-stdout.txt").write_text(out)
    told = word if place == "verifier error" else ""
    (folder / "verifier" / "test-stderr.txt").write_text(told)
    result: dict[str, Any] = {
        "started_at": "2026-12-25T10:00:00Z",
        "exception_info": {"exception_type": "OSError", "exception_message": error}
        if error
        else None,
        "verifier_result": {"rewards": {"reward": reward}},
        "agent_result": {"metadata": {"outcome": "cap", "calls": 8, "quota_used": 0.3}},
    }
    (folder / "result.json").write_text(json.dumps(result))


def step(word: str) -> dict[str, str]:
    return {"command": "python3 search.py", "observation": f"Exit code: 1\nOutput:\n{word.upper()}"}


def screened(word: str, place: str, reward: float, rule: DiskRule, error: str = "") -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw:
        home = Path(raw).resolve()
        job = Job("screen-w01-a1", 1, 1, (TASK, *OTHERS), RUNS)
        for task in job.tasks:
            for run in range(RUNS):
                first = task == TASK and run == 0
                folder = home / "jobs" / job.name / f"{task}__{'ABCDEFGH'[run] * 7}"
                given = (word, place, reward, error) if first else ("", "", float(run < 4), "")
                put_run(folder, *given)
        places = Places(str(home), str(home / "allowlist.json"))
        with contextlib.redirect_stdout(io.StringIO()):
            return harvest(Server(places), places, job, SIGN, rule=rule)


def check_words(result: Result) -> None:
    for word in runs.DISK_SIGNS:
        for place in PLACES:
            for reward in (0.0, 1.0):
                rows = screened(word, place, reward, DiskRule(low_mb=disk.DISK_FULL_MB))
                row = next(row for row in rows if row["trial"] == f"{TASK}__AAAAAAA")
                good = row["graded"] and row["reward"] == reward
                again = next_job((TASK, *OTHERS), rows)
                good = good and judge(TASK, rows).graded == RUNS and again is None
                case = (word, place, row)
                result.require("disk.screen", "printed_words_lose_no_run", good, case)
                result.scenarios += 1


def check_evidence(result: Result) -> None:
    for word in runs.DISK_SIGNS:
        rows = screened("", "", 0.0, DiskRule(), f"docker compose failed: {word.upper()}")
        reasons = [row["unmeasured_reason"] for row in rows]
        good = reasons.count("disk") == 1 and reasons.count(None) == len(rows) - 1
        result.require("disk.screen", "a_harness_error_is_a_disk_loss", good, (word, reasons))
    for low, wanted in ((0, "disk"), (disk.DISK_FULL_MB - 1, "disk"), (5119, None), (None, None)):
        rows = screened("", "", 1.0, DiskRule(low_mb=low))
        good = {row["unmeasured_reason"] for row in rows} == {wanted}
        result.require("disk.screen", "a_full_host_loses_the_job", good, (low, wanted))
        result.scenarios += 1
    rows = screened("enospc", "agent", 0.0, DiskRule(words=True))
    lost = [row["trial"] for row in rows if row["unmeasured_reason"] == "disk"]
    result.require("disk.screen", "the_frozen_rule_reads_words", lost == [f"{TASK}__AAAAAAA"], lost)


def put_job(home: Path, word: str, place: str, error: str) -> Path:
    path, states = home / "st-a.json", home / "states"
    for run in range(RUNS):
        folder = home / "jobs" / "st-a" / f"{STATE}__{run:07d}"
        given = (word, place, 0.0, error) if run == 0 else ("", "", 1.0, "")
        put_run(folder, *given)
        config = {"task": {"path": str(states / STATE)}, "agent": AGENTS["clear"]}
        (folder / "config.json").write_text(json.dumps(config))
    job = {"job_name": "st-a", "jobs_dir": str(home / "jobs"), "n_samples": RUNS}
    tasks = [{"path": str(states / STATE)}]
    path.write_text(json.dumps({**job, "agents": [AGENTS["clear"]], "tasks": tasks}))
    (home / "jobs" / "st-a" / "result.json").write_text('{"finished_at": "x"}')
    return path


def check_export(result: Result) -> None:
    frozen = "frozen"
    for listing, low, word, error, wanted in (
        ("{}", 9000, "ENOSPC", "", (RUNS - 1, RUNS, 0)),
        ("{}", None, "disk quota exceeded", "", (RUNS - 1, RUNS, 0)),
        ("{}", 9000, "", "no space left on device", (RUNS - 1, RUNS - 1, 1)),
        ("{}", 0, "", "", (0, 0, RUNS)),
        (frozen, 0, "ENOSPC", "", (RUNS - 1, RUNS - 1, 1)),
        (frozen, 0, "", "", (RUNS - 1, RUNS, 0)),
    ):
        with (
            tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw,
            patched((disk, "counts_words", lambda text: text == frozen)),
        ):
            home = Path(raw).resolve()
            path = put_job(home, word, "agent", error)
            for folder in ("runner", "screen"):
                (home / folder).mkdir()
            lows = {} if low is None else {"st-a": low}
            (home / "runner" / "state.json").write_text(json.dumps({"disk_min_mb": lows}))
            (home / "screen" / "allowlist.json").write_text(listing)
            found = disk.rule_of(home, "st-a", home / "screen" / "allowlist.json")
            rows = export.job_rows(path, None, found)
            graded = [row for row in rows if row["graded"]]
            passed = sum(row["reward"] == 1 for row in graded)
            lost = sum(row["unmeasured_reason"] == "disk" for row in rows)
            case = (listing, low, word, error)
            good = (passed, len(graded), lost) == wanted
            result.require("disk.export", "only_the_host_loses_a_run", good, (case, passed, lost))
            cells = [*shown(home / "jobs" / "st-a")[0].values()]
            result.require("disk.export", "the_hand_table_agrees", cells == [wanted], (case, cells))
            desk = Desk(home, home / "screen")
            words = sum(run.disk_words for run in desk.runs(path, frozenset({"st-a"})))
            good = words == bool(word and listing != frozen)
            result.require("disk.export", "the_words_are_told", good, (case, words))
            result.scenarios += 1


def check_frozen_list(result: Result) -> None:
    path = Path(__file__).parent.parent / FROZEN
    text = path.read_text(encoding="utf-8")
    good = disk.counts_words(text) and not disk.counts_words(f"{text} ")
    good = good and not disk.counts_words(None)
    result.require("disk.frozen", "only_the_frozen_list_counts_words", good, path.name)


def disk_world(result: Result) -> None:
    check_words(result)
    check_evidence(result)
    check_export(result)
    check_frozen_list(result)


def reads_words(_rule: DiskRule, _result: Any, *texts: str | None) -> bool:
    return runs.has_disk_sign(*texts)


def disk_cases(result: Result) -> None:
    words, host = "printed_words_lose_no_run", "a_full_host_loses_the_job"
    lost = "only_the_host_loses_a_run"
    for bug, wanted in (
        ((screen_rows, "is_disk", reads_words), words),
        ((export, "is_disk", reads_words), lost),
        ((screen_rows, "is_disk", lambda *_: False), "a_harness_error_is_a_disk_loss"),
        ((disk, "DISK_FULL_MB", 0), host),
        ((disk, "WORD_LISTS", frozenset()), "only_the_frozen_list_counts_words"),
    ):
        planted = Result(result.seed)
        with patched(bug):
            disk_world(planted)
        seen = {violation.invariant for violation in planted.violations}
        result.require("disk.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))
