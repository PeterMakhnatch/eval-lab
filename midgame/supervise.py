import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

from midgame.chat import clean_env
from midgame.moments import load_moments, rates_of_others
from midgame.points import refuse_excluded
from midgame.supervisor_prompt import CONTEXT_ENV, build_prompt, command
from midgame.verdict import MOVES

CALL_TIMEOUT_SEC = 900
ATTEMPTS_MAX = 2
AT_ONCE_MAX = 16
OBJECTS_MAX = 1000
NO_MOVE = "the answer names no move"
STATES_MAX = 1000
RATES_TAG = "-rates"
Rates = dict[str, tuple[float, float, float] | None]
MODELS = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-6",
    "opus": "claude-opus-5-6",
    "fable": "claude-fable-5-2",
}
HELPER_MODEL = "claude-haiku-5-5"


class JudgeError(RuntimeError):
    pass


def last_answer(text: str) -> dict:
    start, problem = text.find("{"), "the answer has no JSON object"
    answers: list[dict] = []
    decoder = json.JSONDecoder()
    for _ in range(OBJECTS_MAX):
        if start < 0:
            break
        try:
            answer, end = decoder.raw_decode(text, start)
            answers += [answer] if "choice" in answer else []
        except json.JSONDecodeError as error:
            problem, end = f"the answer is not JSON: {error}", start + 1
        start = text.find("{", end)
    if not answers:
        raise JudgeError(problem if "not JSON" in problem or "{" not in text else NO_MOVE)
    return answers[-1]


def read_answer(text: str) -> dict:
    answer = last_answer(text)
    if answer.get("choice") not in MOVES:
        raise JudgeError(NO_MOVE)
    for move in MOVES:
        rate = answer.get(move, -1)
        if type(rate) not in (int, float) or not 0 <= rate <= 100:
            raise JudgeError(f"the answer has no percentage for {move}")
    return answer


def answered_by(used: dict[str, dict], model: str) -> str:
    if not used:
        return "an unnamed model"
    others = sorted(set(used) - {model, HELPER_MODEL})
    if others:
        return others[0]
    return max(used, key=lambda name: (used[name].get("outputTokens") or 0, name == model))


def read_output(out: bytes, model: str) -> dict:
    try:
        event = json.loads(out)
    except ValueError as error:
        raise JudgeError(f"the output is not JSON: {error}") from error
    if not isinstance(event, dict) or event.get("is_error"):
        raise JudgeError(f"model call failed: {str(event)[:300]}")
    answered = answered_by(event.get("modelUsage") or {}, model)
    if answered != model:
        raise JudgeError(f"{answered} answered, not {model}")
    tokens = int((event.get("usage") or {}).get("output_tokens") or 0)
    answer = read_answer(str(event.get("result") or ""))
    return {**answer, "output_tokens": tokens, "model": answered}


async def ask(model: str, prompt: str) -> dict:
    assert model in MODELS.values() and prompt.strip()
    pipe = asyncio.subprocess.PIPE
    with tempfile.TemporaryDirectory(prefix="midgame-ask-") as folder:
        process = await asyncio.create_subprocess_exec(
            *command(model),
            stdin=pipe,
            stdout=pipe,
            stderr=pipe,
            cwd=folder,
            env=clean_env() | CONTEXT_ENV,
        )
        try:
            out, err = await asyncio.wait_for(
                process.communicate(prompt.encode()), CALL_TIMEOUT_SEC
            )
        except TimeoutError as error:
            raise JudgeError(f"no answer in {CALL_TIMEOUT_SEC} s") from error
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    if process.returncode != 0:
        raise JudgeError(
            f"exit {process.returncode}: {(err or out).decode(errors='replace')[-300:]}"
        )
    return read_output(out, model)


def saved_answer(path: Path) -> dict | None:
    try:
        return read_answer(path.read_text(encoding="utf-8"))
    except (JudgeError, UnicodeDecodeError):
        return None


def save(path: Path, text: str) -> None:
    fresh = path.with_name(f"{path.name}.new")
    path.parent.mkdir(parents=True, exist_ok=True)
    with fresh.open("w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    fresh.replace(path)


def calls_made(path: Path) -> int:
    if not path.exists():
        return 0
    text = path.read_text(encoding="utf-8").strip()
    if not text.isdigit():
        raise ValueError(f"{path} is not a number of calls")
    return int(text)


async def judge(state: Path, name: str, out: Path, rates: Rates | None) -> str:
    folder = name if rates is None else f"{name}{RATES_TAG}"
    target, problem = out / folder / f"{state.name}.json", ""
    if target.exists():
        if saved_answer(target) is not None:
            return ""
        print(f"{folder} {state.name}: the saved answer is not valid", file=sys.stderr)
    line = None if rates is None else rates.get(state.name)
    if rates is not None and line is None:
        return f"{folder} {state.name}: the base rates are unmeasured"
    prompt = build_prompt(state, line)
    counter = out / folder / f"{state.name}.calls"
    made = calls_made(counter)
    if made >= ATTEMPTS_MAX:
        return f"{folder} {state.name}: {made} calls gave no valid answer, no more calls"
    for attempt in range(made + 1, ATTEMPTS_MAX + 1):
        save(counter, f"{attempt}\n")
        try:
            answer = await ask(MODELS[name], prompt)
        except (JudgeError, OSError) as error:
            problem = f"{folder} {state.name} attempt {attempt}: {str(error)[:300]}"
            print(problem, file=sys.stderr, flush=True)
            continue
        save(target, json.dumps({**answer, "attempts": attempt}))
        shown = " ".join(f"{answer[move]:>3}" for move in MOVES)
        print(f"{folder:12} {state.name:44} {answer['choice']:8} {shown}", flush=True)
        return ""
    assert problem, "an unmeasured moment has a problem text"
    return problem


async def judge_all(
    states: list[Path], names: list[str], out: Path, *, at_once: int, rates: Rates | None = None
) -> list[str]:
    assert 1 <= len(states) <= STATES_MAX and names and set(names) <= set(MODELS)
    assert 1 <= at_once <= AT_ONCE_MAX
    for state in states:
        refuse_excluded(state)
    gate = asyncio.Semaphore(at_once)

    async def one(state: Path, name: str) -> str:
        async with gate:
            return await judge(state, name, out, rates)

    problems = await asyncio.gather(*(one(state, name) for state in states for name in names))
    return [problem for problem in problems if problem]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.supervise")
    parser.add_argument("action", choices=("ask",))
    parser.add_argument("states", type=Path, help="folder with 1 folder for each frozen moment")
    parser.add_argument("--out", type=Path, required=True, help="folder for the answers")
    parser.add_argument("--names", nargs="+", choices=sorted(MODELS), required=True)
    parser.add_argument("--at-once", type=int, default=4)
    parser.add_argument("--rates", type=Path, help="data folder: add the line of base rates")
    args = parser.parse_args(argv)
    if not 1 <= args.at_once <= AT_ONCE_MAX:
        parser.error(f"use --at-once from 1 to {AT_ONCE_MAX}")
    try:
        folders = [path for path in sorted(args.states.iterdir()) if path.is_dir()]
        states = [path for path in folders if not path.name.endswith("-s0")]
        if not states:
            raise ValueError(f"{args.states} has no frozen moment")
        rates = None
        if args.rates is not None:
            _, moments = load_moments(args.rates, "a")
            rates = {moment.name: rates_of_others(moments, moment.name) for moment in moments}
        work = judge_all(states, args.names, args.out, at_once=args.at_once, rates=rates)
        problems = asyncio.run(work)
    except (OSError, ValueError) as error:
        print(f"supervise: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    for problem in problems:
        print(f"not measured: {problem}", file=sys.stderr)
    print(f"{len(states) * len(args.names) - len(problems)} answers, {len(problems)} not measured")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
