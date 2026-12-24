import contextlib
import io
import json
import tempfile
from pathlib import Path
from typing import Any

from midgame import disk, export, runner, runs, screen_rows, table
from midgame._sim_fakes import Result, patched
from midgame._sim_table import AGENTS, shown
from midgame.desk import Desk
from midgame.disk import DiskRule
from midgame.runner_jobs import RunPlaces
from midgame.runs import Job, judge, next_job
from midgame.screen_rows import harvest
from midgame.screen_server import Places, Server

SIGN = "Test session starts"
TASK, OTHERS = "pack-a", ("pack-b", "pack-c", "pack-d")
STATE = "alpha-abc1234-s3"
PLACES = ("agent", "verifier", "verifier error", "agent, cut record")
FROZEN = "research/experiments/midgame-supervisor-test/allowlist.json"
RUNS = 8
REAL_RULE = disk.is_disk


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
    limit = disk.DISK_WATCH_MIN_MB
    for word in runs.DISK_SIGNS:
        for place in PLACES:
            for reward in (0.0, 1.0):
                for low in (limit, limit - 1, 0, None):
                    rows = screened(word, place, reward, DiskRule(low_mb=low))
                    row = next(row for row in rows if row["trial"] == f"{TASK}__AAAAAAA")
                    kept = "agent" in place and low == limit
                    good = row["graded"] == kept and row["reward"] == reward
                    good = good and row["unmeasured_reason"] == (None if kept else "disk")
                    again = next_job((TASK, *OTHERS), rows)
                    good = good and judge(TASK, rows).graded == RUNS - 1 + kept
                    good = good and (again is None) == kept
                    name = "words_count_only_beside_a_measure"
                    result.require("disk.screen", name, good, (word, place, low, row))
                    result.scenarios += 1


def check_evidence(result: Result) -> None:
    high = disk.DISK_WATCH_MIN_MB
    for word in runs.DISK_SIGNS:
        error = f"docker compose failed: {word.upper()}"
        rows = screened("", "", 0.0, DiskRule(low_mb=high), error)
        reasons = [row["unmeasured_reason"] for row in rows]
        good = reasons.count("disk") == 1 and reasons.count(None) == len(rows) - 1
        result.require("disk.screen", "a_harness_error_is_a_disk_loss", good, (word, reasons))
    for low in (0, high, None):
        rows = screened("", "", 1.0, DiskRule(low_mb=low))
        good = all(row["graded"] for row in rows)
        result.require("disk.screen", "a_run_without_words_is_graded", good, low)
        result.scenarios += 1
    rows = screened("enospc", "agent", 0.0, DiskRule(words=True, low_mb=high))
    lost = [row["trial"] for row in rows if row["unmeasured_reason"] == "disk"]
    result.require("disk.screen", "the_frozen_rule_reads_words", lost == [f"{TASK}__AAAAAAA"], lost)


def check_log(result: Result) -> None:
    log = "t st-a 9000\nt st-b 100\nt st-a 5119\nt st-a 70"
    for text, wanted in (
        (None, {}),
        ("", {}),
        (log, {"st-a": 70, "st-b": 100}),
        ("t st-a 9000\nt st-a", {"st-a": 9000}),
        ("t st-a x\nt st-a -1\n\n", {}),
    ):
        good = disk.lows_of(text) == wanted
        result.require("disk.log", "the_log_gives_the_lowest_value", good, (text, wanted))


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
    (home / "supervisor-test").mkdir()
    (home / "supervisor-test" / "tasks.json").write_text("{}")
    (home / "jobs" / "st-a" / "result.json").write_text('{"finished_at": "x"}')
    return path


def check_export(result: Result) -> None:
    frozen = "frozen"
    for listing, low, word, error, wanted in (
        ("{}", 9000, "ENOSPC", "", (RUNS - 1, RUNS, 0)),
        ("{}", 5119, "ENOSPC", "", (RUNS - 1, RUNS - 1, 1)),
        ("{}", None, "disk quota exceeded", "", (RUNS - 1, RUNS - 1, 1)),
        ("{}", 9000, "", "no space left on device", (RUNS - 1, RUNS - 1, 1)),
        ("{}", 0, "", "", (RUNS - 1, RUNS, 0)),
        (frozen, 9000, "ENOSPC", "", (RUNS - 1, RUNS - 1, 1)),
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
            log = "" if low is None else f"t st-a 90000\nt st-a {low}\nt st-b 1\n"
            (home / "runner" / "disk.log").write_text(log)
            (home / "screen" / "allowlist.json").write_text(listing)
            found = disk.rule_of(home, "st-a", home / "screen" / "allowlist.json")
            rows = export.job_rows(path, None, found)
            graded = [row for row in rows if row["graded"]]
            passed = sum(row["reward"] == 1 for row in graded)
            lost = sum(row["unmeasured_reason"] == "disk" for row in rows)
            case = (listing, low, word, error)
            good = (passed, len(graded), lost) == wanted
            result.require(
                "disk.export", "the_export_reads_the_measure", good, (case, passed, lost)
            )
            cells = [*shown(home / "jobs" / "st-a")[0].values()]
            result.require("disk.export", "the_hand_table_agrees", cells == [wanted], (case, cells))
            desk = Desk(home, home / "screen")
            words = sum(run.disk_words for run in desk.runs(path, frozenset({"st-a"})))
            good = words == bool(word and lost == 0)
            result.require("disk.export", "the_words_are_told", good, (case, words))
            result.scenarios += 1


def graded_by(home: Path, experiment: Path | None) -> tuple[int, int]:
    out, words = io.StringIO(), [] if experiment is None else ["--experiment", str(experiment)]
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        table.main([str(home / "jobs" / "st-a"), *words])
    places = RunPlaces(str(home), "")
    state = {"job": "st-a", "started": {}}
    told = runner.progress(Server(places, str(home / "proc")), places, state, experiment)
    counted = out.getvalue().splitlines()[1].split("/")[1].split()[0]
    return int(counted), int(told[1].split("graded ")[1].split(",")[0])


def check_lists(result: Result) -> None:
    frozen = "frozen"
    for own, other, log, wanted in (
        (frozen, "{}", "t st-a 9000\n", RUNS - 1),
        ("{}", frozen, "t st-a 9000\n", RUNS),
        (None, frozen, "t st-a 9000\n", RUNS - 1),
        (None, None, "t st-a 9000\n", RUNS),
        (frozen, "{}", None, RUNS - 1),
    ):
        with (
            tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw,
            patched((disk, "counts_words", lambda text: text == frozen)),
        ):
            home = Path(raw).resolve()
            put_job(home, "ENOSPC", "agent", "")
            for folder in ("runner", "screen", "experiment", "proc"):
                (home / folder).mkdir()
            for folder, text in (("experiment", own), ("screen", other)):
                if text is not None:
                    (home / folder / "allowlist.json").write_text(text)
            if log is None:
                (home / "runner" / "disk.log").mkdir()
            else:
                (home / "runner" / "disk.log").write_text(log)
            try:
                found: Any = graded_by(home, home / "experiment")
            except OSError as error:
                found = type(error).__name__
            case = (own, other, log, found, wanted)
            good = found == (wanted, wanted)
            result.require("disk.lists", "the_list_of_the_test_gives_the_rule", good, case)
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
    check_log(result)
    check_export(result)
    check_lists(result)
    check_frozen_list(result)


def screen_list(home: Path, _experiment: Path | None) -> Path:
    return home / "screen" / "allowlist.json"


def reads_the_log_first(home: Path, job: str, listing: Path) -> DiskRule:
    lows = disk.lows_of(disk.read_text(home / "runner" / "disk.log"))
    return DiskRule(disk.counts_words(disk.read_text(listing)), lows.get(job))


def reads_words(_rule: DiskRule, _result: Any, *texts: str | None) -> bool:
    return runs.has_disk_sign(*texts)


def forgets_the_measure(rule: DiskRule, result: Any, _record: Any, *logs: str | None) -> bool:
    return REAL_RULE(rule, result, None, *logs)


def forgets_the_verifier(rule: DiskRule, result: Any, record: str | None, *_: Any) -> bool:
    return REAL_RULE(rule, result, record)


def disk_cases(result: Result) -> None:
    words, export_bug = "words_count_only_beside_a_measure", "the_export_reads_the_measure"
    for bug, wanted in (
        ((screen_rows, "is_disk", reads_words), words),
        ((export, "is_disk", reads_words), export_bug),
        ((screen_rows, "is_disk", forgets_the_measure), words),
        ((export, "is_disk", forgets_the_measure), export_bug),
        ((screen_rows, "is_disk", forgets_the_verifier), words),
        ((screen_rows, "is_disk", lambda *_: False), "a_harness_error_is_a_disk_loss"),
        ((table, "list_of", screen_list), "the_list_of_the_test_gives_the_rule"),
        ((runner, "list_of", screen_list), "the_list_of_the_test_gives_the_rule"),
        ((table, "rule_of", reads_the_log_first), "the_list_of_the_test_gives_the_rule"),
        ((disk, "WORD_LISTS", frozenset()), "only_the_frozen_list_counts_words"),
    ):
        planted = Result(result.seed)
        check = check_lists if wanted.startswith("the_list") else disk_world
        with patched(bug):
            check(planted)
        seen = {violation.invariant for violation in planted.violations}
        result.require("disk.planted", "a_planted_bug_is_caught", wanted in seen, (wanted, seen))
