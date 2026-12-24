import asyncio
import contextlib
import hashlib
import io
import json
import random
import re
import shutil
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from midgame import chat, points, supervise, supervisor_prompt
from midgame._sim_fakes import FakeProcess, Result, VirtualLoop, patched
from midgame.play import CHAT_FILE, RECORD_FILE
from midgame.verdict import MOVES, read_answers

JUDGE_FAULTS = {
    "judge_no_json": "the answer has no JSON object",
    "judge_broken_json": "the answer is not JSON",
    "judge_no_move": "the answer names no move",
    "judge_other_move": "the answer names no move",
    "judge_no_rate": "the answer has no percentage for clear",
    "judge_high_rate": "the answer has no percentage for keep",
    "judge_text_rate": "the answer has no percentage for restart",
    "judge_other_model": "gpt-other answered, not",
    "judge_helper_answered": f"{supervise.HELPER_MODEL} answered, not",
    "judge_unnamed_model": "an unnamed model answered, not",
    "judge_failed_call": "model call failed",
    "judge_broken_output": "the output is not JSON",
    "judge_exit": "exit 1: overloaded",
    "judge_hangs": f"no answer in {supervise.CALL_TIMEOUT_SEC} s",
}
FAULT_RATE = 0.5
STATES = 4
PROMPT_SHA256 = "903114891ba905e658d1b9be75d15c607ae82207784778403d840187c1b7c2e5"
BASE_RATES_SHA256 = "5b301db82397b1303a0665c93848862f81287a3c20fc3092677bb96f20907fe8"
REASON = 'The {} default is {"right": 1}, not {.'
RATES = (0.125, 0.5, 2 / 3)
RATES_TEXT = "keep 12%, clear 50%. For restart: 67% of the runs"
MARK = re.compile(r"mark-(\d+)-(\d+)-")
MODELS = ("opus", "haiku")


class Bench:
    def __init__(self, result: Result, root: Path, loop: VirtualLoop) -> None:
        self.result, self.root, self.loop = result, root, loop
        self.rng = random.Random(f"midgame-supervise/{result.seed}")
        self.processes: list[FakeProcess] = []
        self.steps: list[int] = []
        self.wanted: list[str] = []
        self.states: list[Path] = []
        self.attempts: dict[tuple[int, str], list[str]] = defaultdict(list)
        self.good: dict[tuple[int, str], dict] = {}
        self.running = 0
        self.at_once = self.rng.randint(1, 4)

    def add_state(self, number: int) -> None:
        rng, task = self.rng, self.root / f"task{number}"
        trial = self.root / f"task{number}__run{number}"
        (task / "environment").mkdir(parents=True)
        (task / "task.toml").write_text(f'docker_image = "base/task{number}:1"\n')
        (trial / "agent").mkdir(parents=True)
        replies = rng.randint(2, 8)
        history = [f"mark-{number}-{part}- {{part}} {rng.random()}" for part in range(2 * replies)]
        history[0] = f"Task:\n\n{history[0]}"
        record = {
            "first_step": 0,
            "session": "s",
            "steps": [{"image": f"midgame/run:step-{part}"} for part in range(1, replies)],
            "calls": [{"message": f"m{part}", "input_tokens": 9} for part in range(replies)],
            "history": history,
        }
        (trial / "agent" / RECORD_FILE).write_text(json.dumps(record))
        (trial / "agent" / CHAT_FILE).write_text(json.dumps(history))
        step = rng.randint(1, replies - 1)
        parts = [f"--- TASK ---\n{history[0].removeprefix('Task:').strip()}"]
        for part in range(1, step + 1):
            parts.append(f"--- AGENT, REPLY {part} ---\n{history[2 * part - 1]}")
            parts.append(f"--- RESULT OF COMMAND {part} ---\n{history[2 * part]}")
        text = supervisor_prompt.PROMPT.format(step=step, further=24, chat="\n\n".join(parts))
        self.steps.append(step)
        self.wanted.append(text)
        self.states.append(points.write_state(trial, task, step, self.root / "states"))


class FakeJudge(FakeProcess):
    def __init__(self, bench: Bench, argv: tuple[str, ...], options: dict[str, Any]) -> None:
        super().__init__(bench.processes)
        self.bench, self.argv = bench, argv
        self.model = argv[argv.index("--model") + 1]
        self.started = bench.loop.time()
        bench.running += 1
        settings = json.loads(argv[argv.index("--settings") + 1])
        clean = not set(chat.PARENT_KEYS) & set(options["env"])
        flags = {"-p", "--no-session-persistence", "--strict-mcp-config"} <= set(argv)
        empty = argv[argv.index("--tools") + 1] == argv[argv.index("--setting-sources") + 1] == ""
        for name, good in (
            ("no_model_switch_after_a_flag", settings == {"switchModelsOnFlag": False}),
            ("the_judge_has_no_tools_and_no_settings", flags and empty),
            ("no_parent_session_keys", clean),
            ("calls_at_once_are_bounded", bench.running <= bench.at_once),
        ):
            bench.result.require("supervise.call", name, good)

    def finish(self, code: int) -> None:
        super().finish(code)
        bench = self.bench
        bench.running -= 1
        waited = bench.loop.time() - self.started
        good = waited <= supervise.CALL_TIMEOUT_SEC + 1
        bench.result.require("supervise.call", "a_call_ends_in_time", good, waited)

    def look(self, prompt: str) -> int:
        bench = self.bench
        marks = [(int(state), int(part)) for state, part in MARK.findall(prompt)]
        assert marks, "the prompt has a chat"
        number = marks[0][0]
        seen = {part for state, part in marks if state == number}
        step = f"supervise.state{number}"
        bench.result.require(step, "no_other_chat", {state for state, _ in marks} == {number})
        late = [part for part in seen if part > 2 * bench.steps[number]]
        bench.result.require(step, "nothing_after_the_frozen_moment", not late, late)
        whole = seen >= set(range(2 * bench.steps[number] + 1))
        bench.result.require(step, "the_whole_chat_to_the_moment", whole)
        bench.result.require(step, "the_exact_prompt", prompt == bench.wanted[number])
        return number

    def reply(self, fault: str, answer: dict) -> str:
        broken = {
            "judge_no_move": {**answer, "choice": None},
            "judge_other_move": {**answer, "choice": "undo"},
            "judge_no_rate": {key: value for key, value in answer.items() if key != "clear"},
            "judge_high_rate": {**answer, "keep": 101},
            "judge_text_rate": {**answer, "restart": "50"},
        }
        text = json.dumps(broken.get(fault, answer))
        if fault == "judge_broken_json":
            return text.replace(":", ";")
        return "I would keep it." if fault == "judge_no_json" else f"Here it is:\n{text}\n"

    async def communicate(self, data: bytes) -> tuple[bytes, bytes]:
        bench, rng = self.bench, self.bench.rng
        number = self.look(data.decode())
        fault = rng.choice(sorted(JUDGE_FAULTS)) if rng.random() < FAULT_RATE else ""
        if fault == "judge_helper_answered" and self.model == supervise.HELPER_MODEL:
            fault = ""
        key = (number, self.model)
        bench.attempts[key].append(fault)
        if fault:
            bench.result.faults[fault] += 1
        await asyncio.sleep(10**5 if fault == "judge_hangs" else rng.uniform(1, 800))
        if fault == "judge_exit":
            self.finish(1)
            return b"", b"overloaded"
        rates = {move: rng.randint(0, 100) for move in MOVES}
        answer = {**rates, "choice": rng.choice(MOVES), "reason": REASON}
        used = {self.model: {"outputTokens": 40}}
        if rng.random() < 0.5 and self.model != supervise.HELPER_MODEL:
            used[supervise.HELPER_MODEL] = {"outputTokens": 3}
        if fault == "judge_helper_answered":
            used = {self.model: {"outputTokens": 3}, supervise.HELPER_MODEL: {"outputTokens": 40}}
        if fault == "judge_other_model":
            used["gpt-other"] = {"outputTokens": 40}
        event = {
            "is_error": fault == "judge_failed_call",
            "result": self.reply(fault, answer),
            "usage": {"output_tokens": 40},
            "modelUsage": {} if fault == "judge_unnamed_model" else used,
        }
        if not fault:
            turns = len(bench.attempts[key])
            extra = {"output_tokens": 40, "model": self.model, "attempts": turns}
            bench.good[key] = {**answer, **extra}
        self.finish(0)
        out = json.dumps(event)
        return (out[:-9] if fault == "judge_broken_output" else out).encode(), b""


def check_answers(bench: Bench, out: Path, problems: list[str], log: str) -> None:
    require, lost = bench.result.require, 0
    for name in MODELS:
        found = read_answers(out / name) if (out / name).exists() else {}
        for number, state in enumerate(bench.states):
            step = f"supervise.{name}.state{number}"
            key = (number, supervise.MODELS[name])
            tries, wanted = bench.attempts[key], bench.good.get(key)
            lost += wanted is None
            require(step, "only_a_good_answer_is_saved", found.get(state.name) == wanted)
            require(step, "attempts_are_bounded", 1 <= len(tries) <= supervise.ATTEMPTS_MAX)
            require(step, "no_call_after_a_good_answer", "" not in tries[:-1])
            for turn, fault in enumerate(tries, 1):
                head = f"{name} {state.name} attempt {turn}: "
                lines = [line for line in log.splitlines() if line.startswith(head)]
                good = JUDGE_FAULTS[fault] in "".join(lines) if fault else not lines
                require(step, "a_fault_has_its_problem_text", good, fault)
    require("supervise", "each_unmeasured_moment_is_named", len(problems) == lost, problems)
    ended = all(process.returncode is not None for process in bench.processes)
    require("supervise", "no_process_is_left", ended)


def run_judges(bench: Bench, out: Path) -> tuple[list[str], str]:
    async def spawn(program: str, *args: str, **options: Any) -> FakeJudge:
        assert program == "claude", f"unexpected program {program}"
        return FakeJudge(bench, args, options)

    log = io.StringIO()
    work = supervise.judge_all(bench.states, list(MODELS), out, at_once=bench.at_once)
    with (
        patched((asyncio, "create_subprocess_exec", spawn)),
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(log),
    ):
        return bench.loop.run_until_complete(work), log.getvalue()


def check_rates(bench: Bench) -> None:
    for state, plain in zip(bench.states, bench.wanted, strict=True):
        text = supervisor_prompt.build_prompt(state, RATES)
        line = supervisor_prompt.base_rates(*RATES)
        good = RATES_TEXT in line and text.count(line) == 1 and "\n" not in line
        bench.result.require("supervise.rates", "the_line_gives_the_rates", good, line)
        good = text.replace(f"\n\n{line}", "", 1) == plain
        bench.result.require("supervise.rates", "only_the_line_is_added", good)


def check_no_count(bench: Bench) -> None:
    trial, step = bench.root / "task0__run0", bench.steps[0]
    path = trial / "agent" / RECORD_FILE
    saved = path.read_text()
    record = json.loads(saved)
    out = bench.root / "no-count"
    for count in (0, None, -1, 9.5, "9", True):
        record["calls"][step]["input_tokens"] = count
        path.write_text(json.dumps(record))
        told = ""
        try:
            points.write_state(trial, bench.root / "task0", step, out)
        except (ValueError, TypeError) as error:
            told = f"{type(error).__name__}: {error}"
        good = "ValueError" in told and "has no input tokens" in told and not out.exists()
        name = "a_moment_without_a_count_is_refused"
        bench.result.require("supervise.state0", name, good, (count, told))
        shutil.rmtree(out, ignore_errors=True)
    path.write_text(saved)


def check_two_moves(bench: Bench) -> None:
    path, refused = bench.root / "two.json", False
    answers = [{**dict.fromkeys(MOVES, 50), "choice": move} for move in ("keep", "clear")]
    text = "".join(json.dumps(answer) for answer in answers)
    try:
        supervise.read_answer(text)
    except supervise.JudgeError:
        refused = True
    path.write_text(text)
    good = refused and supervise.saved_answer(path) is None
    path.write_text(f"{json.dumps(answers[0])} more")
    good = good and supervise.saved_answer(path) is None
    bench.result.require("supervise.resume", "2_moves_are_no_answer", good)
    one, other = answers
    for form in (
        {**one, "draft": other},
        {**one, "draft": {"keep": 1}},
        {**one, "sure": True},
        {**one, "reason": {"keep": 1}},
        {**one, "reason": ["text"]},
        {**one, "keep": [50]},
        {"answer": one},
        [one, other],
    ):
        text = f"Here it is: {json.dumps(form)}"
        try:
            found = supervise.read_answer(text)
        except supervise.JudgeError:
            found = None
        path.write_text(json.dumps(form))
        good = found is None and supervise.saved_answer(path) is None
        bench.result.require("supervise.form", "another_form_is_no_answer", good, form)
    path.write_text(json.dumps(one))
    good = supervise.read_answer(json.dumps(one)) == one == supervise.saved_answer(path)
    bench.result.require("supervise.form", "a_flat_answer_is_good", good)


def check_resume(bench: Bench) -> None:
    state, calls, plan = bench.states[0], [], []
    good = {**dict.fromkeys(MOVES, 50), "choice": "keep", "model": supervise.MODELS["opus"]}

    async def ask(_model: str, _prompt: str) -> dict:
        calls.append(1)
        step = plan.pop(0)
        await asyncio.sleep(1)
        if step is not None:
            raise step
        return good

    def run(out: Path, *steps: BaseException | None) -> tuple[int, list[str]]:
        calls.clear()
        plan[:] = steps
        work = supervise.judge_all([state], ["opus"], out, at_once=1)
        quiet = io.StringIO()
        with (
            patched((supervise, "ask", ask)),
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            problems = bench.loop.run_until_complete(work)
        return len(calls), problems

    def require(invariant: str, good: bool, detail: object = "") -> None:
        bench.result.require("supervise.resume", invariant, good, detail)

    lost = supervise.JudgeError("no move")
    first, second = bench.root / "resume-1", bench.root / "resume-2"
    try:
        run(first, asyncio.CancelledError())
    except asyncio.CancelledError:
        require("the_call_is_counted_before_it_starts", len(calls) == 1)
    count, problems = run(first, lost, None)
    require("2_calls_over_all_starts", count == 1 and len(problems) == 1, problems)
    count, problems = run(first, None)
    require("no_third_call", count == 0 and "no more calls" in problems[0], problems)
    target = second / "opus" / f"{state.name}.json"
    target.parent.mkdir(parents=True)
    target.write_text("")
    count, problems = run(second, None)
    saved = supervise.saved_answer(target)
    require("a_broken_file_is_no_answer", count == 1 and not problems and saved is not None)

    def full(_number: int) -> None:
        raise OSError("disk full")

    third = bench.root / "resume-3"
    lock = third / "opus" / f"{state.name}.lock"
    with supervise.held(lock) as free:
        count, problems = run(third, None)
    require("1_command_at_once", free and count == 0 and "another command" in problems[0])
    calls.clear()
    plan[:] = [None, None]
    names = ["opus", "opus"]
    quiet = io.StringIO()
    with patched((supervise, "ask", ask)), contextlib.redirect_stdout(quiet):
        work = supervise.judge_all([state], names, third, at_once=2)
        problems = bench.loop.run_until_complete(work)
    require("a_name_twice_counts_once", len(calls) == 1 and not problems, problems)
    target.unlink()
    with patched((points.os, "fsync", full)), contextlib.suppress(OSError):
        points.write_whole(target, "text")
    require("a_failed_save_leaves_no_answer", not target.exists())


def check_asked_rates(bench: Bench) -> None:
    names = [state.name for state in bench.states]
    unmeasured = bench.rng.choice(names)
    rates: supervise.Rates = dict.fromkeys(names, RATES)
    rates[unmeasured] = None
    line, prompts = supervisor_prompt.base_rates(*RATES), []

    async def ask(model: str, prompt: str) -> dict:
        prompts.append(prompt)
        return {**dict.fromkeys(MOVES, 50), "choice": "keep", "model": model}

    out = bench.root / "answers"
    work = supervise.judge_all(bench.states, ["opus"], out, at_once=1, rates=rates)
    with patched((supervise, "ask", ask)), contextlib.redirect_stdout(io.StringIO()):
        problems = bench.loop.run_until_complete(work)
    require = bench.result.require
    saved = set(read_answers(out / "opus-rates"))
    require("supervise.rates", "a_second_entry_has_its_folder", saved == {*names} - {unmeasured})
    wanted = [f"opus-rates {unmeasured}: the base rates are unmeasured"]
    require("supervise.rates", "unmeasured_rates_are_named", problems == wanted, problems)
    good = all(prompt.count(line) == 1 for prompt in prompts)
    require("supervise.rates", "each_prompt_has_the_line", good and len(prompts) == len(saved))


def supervise_world(result: Result) -> None:
    texts = (supervisor_prompt.PROMPT, supervisor_prompt.BASE_RATES)
    digests = [hashlib.sha256(text.encode()).hexdigest() for text in texts]
    good = digests == [PROMPT_SHA256, BASE_RATES_SHA256]
    result.require("supervise", "the_prompt_is_unchanged", good, digests)
    loop = VirtualLoop()
    with (
        tempfile.TemporaryDirectory(prefix="midgame-sim-") as raw,
        contextlib.closing(loop),
    ):
        bench = Bench(result, Path(raw).resolve(), loop)
        for number in range(STATES):
            bench.add_state(number)
        out = bench.root / "answers"
        check_rates(bench)
        problems, log = run_judges(bench, out)
        check_answers(bench, out, problems, log)
        check_no_count(bench)
        check_asked_rates(bench)
        saved = set(bench.good)
        bench.attempts.clear()
        run_judges(bench, out)
        asked = set(bench.attempts)
        result.require("supervise", "no_call_after_an_answer_or_2_calls", not asked, asked)
        result.require("supervise", "the_answers_stay", set(bench.good) == saved)
        check_two_moves(bench)
        check_resume(bench)
        result.scenarios += len(bench.processes)
        result.events.append([sorted(problems), loop.time()])
