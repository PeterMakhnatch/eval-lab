import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Protocol

from midgame.shell import Outcome, render

STEPS_MAX = 200
DONE_LINE = "TASK COMPLETE"
BLOCK = re.compile(r"^```(?:bash|sh|shell)[ \t]*\n(.*?)^```[ \t]*$", re.DOTALL | re.MULTILINE)

SYSTEM = f"""You are an engineer who solves a task in a Linux container through a shell.

In each reply, write one or two short sentences about what you do next. Then give exactly one command in a block:

```bash
your command
```

Rules:
- You see the exit code and the output of your command. Long output is cut in the middle.
- Each command runs in a new shell in the start directory. Files stay. Directory changes, variables and background processes do not stay.
- A command stops after 120 seconds. No command can wait for input.
- Nobody can answer questions. Make a sensible choice and continue.
- Check your work before you finish. When the task is complete, reply with the single line {DONE_LINE} and no block."""

REMINDER = f"Your reply had no command block. Give exactly one ```bash block, or the single line {DONE_LINE}."


class Reply(Protocol):
    text: str
    message: str
    input_tokens: int
    cached_tokens: int
    output_tokens: int


class Chat(Protocol):
    async def ask(self, text: str) -> Reply: ...


@dataclass(frozen=True)
class Call:
    message: str
    input_tokens: int
    cached_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class Step:
    index: int
    reply: str
    command: str
    code: int | None
    stopped: str
    observation: str
    image: str


@dataclass
class Record:
    session: str
    history: list[str]
    first_step: int
    outcome: str = "open"
    steps: list[Step] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)

    def tokens(self, name: str) -> int:
        return sum(getattr(call, name) for call in self.calls)

    def as_dict(self) -> dict:
        return asdict(self)


def first_message(instruction: str) -> str:
    assert instruction.strip()
    return f"Task:\n\n{instruction.strip()}"


def parse(text: str) -> tuple[str, str]:
    blocks = BLOCK.findall(text)
    if blocks and blocks[0].strip():
        return "command", blocks[0].strip("\n")
    done = any(line.strip().strip("*`# .") == DONE_LINE for line in text.splitlines())
    return ("done", "") if done else ("malformed", "")


async def play(
    chat: Chat,
    execute: Callable[[str], Awaitable[Outcome]],
    snapshot: Callable[[int], Awaitable[str]],
    record: Record,
    steps_max: int,
) -> None:
    assert 0 < steps_max <= STEPS_MAX
    assert len(record.history) == 2 * record.first_step + 1, "a state ends with a user message"
    for index in range(record.first_step + 1, record.first_step + steps_max + 1):
        reply = await chat.ask(record.history[-1])
        tokens = (reply.input_tokens, reply.cached_tokens, reply.output_tokens)
        record.calls.append(Call(reply.message, *tokens))
        record.history.append(reply.text)
        kind, command = parse(reply.text)
        if kind == "done":
            record.outcome = "done"
            break
        result = await execute(command) if kind == "command" else None
        observation = render(result) if result else REMINDER
        image = await snapshot(index)
        code, stopped = (result.code, result.stopped) if result else (None, "")
        record.steps.append(Step(index, reply.text, command, code, stopped, observation, image))
        record.history.append(observation)
    else:
        record.outcome = "cap"
    assert record.outcome in ("done", "cap")
    assert len(record.history) == 2 * (record.first_step + len(record.calls)) + (
        record.outcome == "cap"
    )
