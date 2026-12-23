import asyncio
import contextlib
import io
import json
import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from statistics import fmean
from typing import Any

from midgame import scores, supervise, supervisor_verdict
from midgame._sim_fakes import FakeProcess, patched
from midgame.moments import Moment, load_moments
from midgame.supervisor_prompt import base_rates, build_prompt
from midgame.verdict import MOVES, Counts

Require = Callable[..., None]


class Judge(FakeProcess):
    def __init__(self, prompts: list[str], argv: tuple[str, ...]) -> None:
        super().__init__([])
        self.prompts, self.model = prompts, argv[argv.index("--model") + 1]

    async def communicate(self, data: bytes) -> tuple[bytes, bytes]:
        self.prompts.append(data.decode())
        answer = {**dict.fromkeys(MOVES, 50), "choice": MOVES[len(self.prompts) % 3]}
        used = {self.model: {"outputTokens": 40}}
        event = {"result": json.dumps(answer), "usage": {"output_tokens": 40}, "modelUsage": used}
        self.finish(0)
        return json.dumps(event).encode(), b""


def ask(*words: str) -> tuple[int, list[str]]:
    prompts: list[str] = []

    async def spawn(program: str, *argv: str, **_options: Any) -> Judge:
        assert program == "claude"
        return Judge(prompts, argv)

    quiet = io.StringIO()
    with (
        patched((asyncio, "create_subprocess_exec", spawn)),
        contextlib.redirect_stdout(quiet),
        contextlib.redirect_stderr(quiet),
    ):
        return supervise.main(["ask", *words]), prompts


def counts_of(truth: list[dict], batch: str, state: str, origin: str) -> Counts:
    found: Counts = {}
    for move in MOVES:
        name = origin if move == "restart" else state
        mine = [
            r for r in truth if (r["job"], r["state"], r["move"]) == (f"st-{batch}", name, move)
        ]
        graded = [row["reward"] for row in mine if row["reason"] == ""]
        found[move] = (sum(reward == 1 for reward in graded), len(graded))
    return found


def true_moments(truth: list[dict], stay: dict[str, dict]) -> list[Moment]:
    found = []
    for task, item in stay.items():
        for name in [moment["state"] for moment in item["moments"]]:
            cells = [counts_of(truth, batch, name, item["origin"]) for batch in "ab"]
            found.append(Moment(name, task, cells[0], cells[1]))
    return sorted(found, key=lambda moment: moment.name)


def true_prompts(states: Path, moments: list[Moment]) -> Counter[str]:
    prompts: Counter[str] = Counter()
    for moment in moments:
        rates, count = [], sum(m.task == moment.task for m in moments) - 1
        for move in ("keep", "clear"):
            others = [m.a[move] for m in moments if m.task == moment.task and m is not moment]
            rates.append([passed / runs for passed, runs in others if runs >= 6])
        passed, runs = moment.a["restart"]
        if all(len(column) == count for column in rates) and count and runs >= 6:
            line = (fmean(rates[0]), fmean(rates[1]), passed / runs)
            assert base_rates(*line)
            prompts[build_prompt(states / moment.name, line)] += 1
    return prompts


def decide(home: Path, experiment: Path, ledger: Path, *more: str) -> tuple[int, str]:
    data, out = home / "supervisor-test", io.StringIO()
    argv = [str(data), "--allowlist", str(experiment / "allowlist.json"), "--ledger", str(ledger)]
    argv += ["--supervisors", str(home / "answers"), "--states", str(home / "states-st"), *more]
    with (
        patched((scores, "DRAWS", 40)),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(out),
    ):
        return supervisor_verdict.main(argv), out.getvalue()


def check_no_tasks(home: Path, experiment: Path, ledger: Path, require: Require) -> None:
    rows = ledger.read_text().splitlines(keepends=True)
    extra = home / "more.jsonl"
    extra.write_text(json.dumps({**json.loads(rows[0]), "job": "restart-check"}) + "\n")
    code, text = decide(home, experiment, ledger, "--more-runs", str(extra))
    require("more_runs_have_their_cost", f"for {len(rows) + 1} runs (limit" in text, text)
    good = code == 0 and text.endswith("\nVERDICT: stop (criteria 5)\n")
    require("too_few_tasks_stop_the_test", good, text)


def check_last_line(text: str, require: Require) -> None:
    states = re.findall(r"^criterion (\d): (met|not met|unmeasured): ", text, re.MULTILINE)
    named = {kind: ", ".join(n for n, state in states if state == kind) for _, kind in states}
    wanted = "VERDICT: go (permits the larger test only)"
    if "met" in named:
        wanted = f"VERDICT: stop (criteria {named['met']})"
    elif "unmeasured" in named:
        wanted = f"VERDICT: none, criteria {named['unmeasured']} are unmeasured"
    good = [n for n, _ in states] == list("12345") and text.splitlines()[-1] == wanted
    require("the_last_line_is_the_verdict", good, text[-900:])


def check_all_left(
    home: Path, experiment: Path, ledger: Path, truth: list[dict], require: Require
) -> None:
    code, prompts = ask(str(home / "states-st"), *words_of(home, "answers"))
    require("no_moment_is_asked", code == 1 and not prompts)
    code, text = decide(home, experiment, ledger)
    runs = len(truth) + len(ledger.read_text().splitlines())
    good = code == 0 and f"for {runs} runs (limit" in text
    require("runs_of_tasks_that_left_have_their_cost", good, (runs, text))
    check_last_line(text, require)


def words_of(home: Path, out: str) -> tuple[str, ...]:
    data = str(home / "supervisor-test")
    return "--data", data, "--out", str(home / out), "--names", "opus"


def check_report(
    home: Path,
    experiment: Path,
    ledger: Path,
    truth: list[dict],
    stay: dict[str, dict],
    require: Require,
) -> None:
    states, data = home / "states-st", home / "supervisor-test"
    if not stay:
        check_all_left(home, experiment, ledger, truth, require)
        return
    moments = true_moments(truth, stay)
    folders = [states / moment.name for moment in moments]
    code, prompts = ask(str(states), *words_of(home, "answers"))
    wanted = Counter(build_prompt(folder) for folder in folders)
    require("each_moment_is_asked_once", code == 0 and Counter(prompts) == wanted, len(prompts))
    require("the_true_counts", load_moments(data)[1] == moments, moments)
    code, prompts = ask(str(states), *words_of(home, "answers"), "--rates")
    require("the_true_base_rates", Counter(prompts) == true_prompts(states, moments), len(prompts))
    code, text = decide(home, experiment, ledger)
    require("the_verdict_runs", code == 0, text)
    check_last_line(text, require)
    runs = len(truth) + len(ledger.read_text().splitlines())
    require("each_run_has_its_cost", f"for {runs} runs (limit" in text, (runs, text))
    require("the_second_entry_is_shown", "\nopus-rates " in text or not prompts, text)
    path, done = data / "export-a.jsonl", data / "export-a.jsonl.done"
    saved, count = path.read_text(), done.read_text()
    lines = saved.splitlines(keepends=True)
    path.write_text("".join(lines[:-1]))
    code, text = decide(home, experiment, ledger)
    require("a_cut_export_is_refused", code == 1 and "is not complete" in text, text)
    path.write_text(saved + next(line for line in lines if '"trial": null' not in line))
    done.write_text(str(len(lines) + 1))
    code, text = decide(home, experiment, ledger)
    require("a_run_listed_twice_is_refused", code == 1 and "listed twice" in text, text)
    code, prompts = ask(str(states), *words_of(home, "other"), "--rates")
    require("no_base_rates_from_a_run_listed_twice", code == 1 and not prompts)
    path.write_text(saved)
    done.write_text(count)
    path = home / "answers" / "opus" / f"{folders[0].name}.json"
    saved = path.read_text()
    path.write_text(json.dumps({**json.loads(saved), "model": "other"}))
    code, text = decide(home, experiment, ledger)
    require("an_answer_of_another_model_is_refused", code == 1 and "answered, not" in text, text)
    path.write_text("")
    code, text = decide(home, experiment, ledger)
    named = "no valid answer: opus/" in text and "\nVERDICT: " in text
    require("a_broken_answer_is_named", code == 0 and named, text)
    path.write_text(saved)
