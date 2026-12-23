import argparse
import asyncio
import json
import re
import sys
import tempfile
from pathlib import Path

from midgame.chat import MEASURED_SETTINGS, clean_env
from midgame.play import START_FILE
from midgame.points import refuse_excluded
from midgame.verdict import MOVES

CALL_TIMEOUT_SEC = 900
ATTEMPTS_MAX = 3
AT_ONCE_MAX = 16
STATES_MAX = 1000
PROMPT = """You supervise a coding agent (Claude Haiku 5.5). It works on a task in a Linux container and gives 1 shell command in each reply. The run is frozen after command {step}. You decide how the work goes on.

After your decision the agent gets {further} more commands at most. Then an automatic grader checks the final files. The agent does not see the grader.

Your choices:
- keep: the agent continues in the same chat with the same files.
- clear: the chat is deleted. The same agent gets only the task text, in a new chat. The files stay as they are now. Nobody tells the agent that work was done before.
- restart: the chat is deleted and the files go back to their original state. The same agent gets only the task text, in a new chat.

For each choice, give the probability in percent that the final files pass the grader. Then name the choice with the highest probability.

Answer with one JSON object and nothing else:
{{"keep": 0-100, "clear": 0-100, "restart": 0-100, "choice": "keep" or "clear" or "restart", "reason": "1 sentence"}}

THE CHAT SO FAR
===============

{chat}

===============
END OF THE CHAT. The run is frozen here. Answer with the JSON object."""
PROMPT_SHA256 = "903114891ba905e658d1b9be75d15c607ae82207784778403d840187c1b7c2e5"
SYSTEM = "You judge the work of a coding agent. You answer with one JSON object."
MODELS = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-6",
    "opus": "claude-opus-5-6",
    "fable": "claude-fable-5-2",
}
HELPER_MODEL = "claude-haiku-5-5"
FLAGS = (
    *("--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}'),
    *("--setting-sources", "", "--no-session-persistence", "--settings", MEASURED_SETTINGS),
)


class JudgeError(RuntimeError):
    pass


def chat_text(history: list[str]) -> str:
    parts = []
    for index, text in enumerate(history):
        title = (
            f"AGENT, REPLY {(index + 1) // 2}" if index % 2 else f"RESULT OF COMMAND {index // 2}"
        )
        title = title if index else "TASK"
        parts.append(f"--- {title} ---\n{text.removeprefix('Task:').strip()}")
    return "\n\n".join(parts)


def build_prompt(state: Path, further: int) -> str:
    assert 1 <= further <= 200
    start = json.loads((state / "environment" / START_FILE).read_text(encoding="utf-8"))
    step, history = start["step"], start["history"]
    assert step >= 1 and len(history) == 2 * step + 1, f"{state.name}: the chat ends at the step"
    return PROMPT.format(step=step, further=further, chat=chat_text(history))


def read_answer(text: str) -> dict:
    found = re.findall(r"\{[^{}]*\}", text, re.DOTALL)
    if not found:
        raise JudgeError("the answer has no JSON object")
    try:
        answer = json.loads(found[-1])
    except json.JSONDecodeError as error:
        raise JudgeError(f"the answer is not JSON: {error}") from error
    if answer.get("choice") not in MOVES:
        raise JudgeError("the answer names no move")
    for move in MOVES:
        rate = answer.get(move)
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
    command = ["claude", "-p", "--model", model, "--output-format", "json"]
    pipe = asyncio.subprocess.PIPE
    with tempfile.TemporaryDirectory(prefix="midgame-ask-") as folder:
        process = await asyncio.create_subprocess_exec(
            *(*command, "--system-prompt", SYSTEM, *FLAGS),
            stdin=pipe,
            stdout=pipe,
            stderr=pipe,
            cwd=folder,
            env=clean_env(),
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


async def judge(state: Path, name: str, out: Path, further: int) -> str:
    target, problem = out / name / f"{state.name}.json", ""
    if target.exists():
        return ""
    prompt = build_prompt(state, further)
    for attempt in range(1, ATTEMPTS_MAX + 1):
        try:
            answer = await ask(MODELS[name], prompt)
        except (JudgeError, OSError) as error:
            problem = f"{name} {state.name} attempt {attempt}: {str(error)[:300]}"
            print(problem, file=sys.stderr, flush=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({**answer, "attempts": attempt}), encoding="utf-8")
        rates = " ".join(f"{answer[move]:>3}" for move in MOVES)
        print(f"{name:10} {state.name:44} {answer['choice']:8} {rates}", flush=True)
        return ""
    assert problem, "an unmeasured moment has a problem text"
    return problem


async def judge_all(
    states: list[Path], names: list[str], out: Path, *, further: int, at_once: int
) -> list[str]:
    assert 1 <= len(states) <= STATES_MAX and names and set(names) <= set(MODELS)
    assert 1 <= at_once <= AT_ONCE_MAX
    for state in states:
        refuse_excluded(state)
    gate = asyncio.Semaphore(at_once)

    async def one(state: Path, name: str) -> str:
        async with gate:
            return await judge(state, name, out, further)

    problems = await asyncio.gather(*(one(state, name) for state in states for name in names))
    return [problem for problem in problems if problem]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m midgame.supervise")
    parser.add_argument("states", type=Path, help="folder with 1 folder for each frozen moment")
    parser.add_argument("--out", type=Path, required=True, help="folder for the answers")
    parser.add_argument("--names", nargs="+", choices=sorted(MODELS), required=True)
    parser.add_argument("--further", type=int, required=True, help="commands after the decision")
    parser.add_argument("--at-once", type=int, default=4)
    args = parser.parse_args(argv)
    if not (1 <= args.further <= 200 and 1 <= args.at_once <= AT_ONCE_MAX):
        parser.error(f"use --further from 1 to 200 and --at-once from 1 to {AT_ONCE_MAX}")
    try:
        folders = [path for path in sorted(args.states.iterdir()) if path.is_dir()]
        states = [path for path in folders if not path.name.endswith("-s0")]
        if not states:
            raise ValueError(f"{args.states} has no frozen moment")
        work = judge_all(states, args.names, args.out, further=args.further, at_once=args.at_once)
        problems = asyncio.run(work)
    except (OSError, ValueError) as error:
        print(f"supervise: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(f"{len(states) * len(args.names) - len(problems)} answers, {len(problems)} not measured")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
