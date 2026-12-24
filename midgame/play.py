import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Protocol

from midgame.chat import Reply
from midgame.shell import Outcome, render
from midgame.stops import was_stopped

STEPS_MAX = 200
START_FILE = "midgame.json"
CHAT_FILE = "midgame-chat.jsonl"
RECORD_FILE = "midgame-record.json"
LAST_LINES = {"TASK COMPLETE": "done", "CANNOT COMPLETE": "quit"}
BLOCK = re.compile(r"^```(?:bash|sh|shell)[ \t]*\n(.*?)^```[ \t]*$", re.DOTALL | re.MULTILINE)
CLOSING_TAG = re.compile(r"\s*(</[A-Za-z][A-Za-z0-9_-]*>)\s*\Z")
HEREDOC = re.compile(
    r"""(?<!<)<<(?!<)(?:(-?)[ \t]*((?:'[^'\n]*'|"[^"\\\n]*"|\\.|[^\s;&|<>()'"\\])+)(?=[\s;&|<>()]|\Z))?"""
)
WORD_PART = re.compile(r"""'([^']*)'|"([^"]*)"|\\(.)|([^'"\\])""")
QUOTES_NOT_CLEAR = re.compile(r"""[`#]|\$[({'"]""")
ODD_BACKSLASHES = re.compile(r"(?<!\\)(?:\\\\)*\\\Z")
TAGS_MAX = 8

SYSTEM = """You are an engineer who solves a task in a Linux container through a shell.

In each reply, write one or two short sentences about what you do next. Then give exactly one command in a block:

```bash
your command
```

Rules:
- You see the exit code and the output of your command. Long output is cut in the middle.
- Each command runs in a new shell in the start directory. Files stay. Directory changes, variables and background processes do not stay.
- A command stops after 120 seconds. No command can wait for input.
- Nobody can answer questions. Make a sensible choice and continue.
- Check your work before you finish. When the task is complete, reply with the single line TASK COMPLETE and no block."""

REMINDER = (
    "Your reply had no command block, so nothing ran. To continue, give exactly one ```bash block."
    " To stop here, reply with the single line TASK COMPLETE or the single line CANNOT COMPLETE."
)


class Chat(Protocol):
    async def ask(self, text: str) -> Reply: ...


@dataclass(frozen=True)
class Call:
    message: str
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    signs: dict | None = None


@dataclass(frozen=True)
class Step:
    index: int
    reply: str
    command: str
    code: int | None
    stopped: str
    observation: str
    image: str
    tags_removed: int | None = None


@dataclass
class Record:
    session: str
    history: list[str]
    first_step: int
    outcome: str = "open"
    steps: list[Step] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    ending: dict | None = None
    token_check: dict | None = None

    def tokens(self, name: str) -> int:
        return sum(getattr(call, name) for call in self.calls)

    def first_reply_stopped(self) -> bool | None:
        if self.calls:
            return was_stopped(self.calls[0].signs)
        return was_stopped(self.ending["signs"]) if self.ending else None

    def as_dict(self) -> dict:
        found = asdict(self)
        found["first_reply_stopped"] = self.first_reply_stopped()
        for step in found["steps"]:
            if step["tags_removed"] is None:
                del step["tags_removed"]
        return found


def first_message(instruction: str) -> str:
    assert instruction.strip()
    return f"Task:\n\n{instruction.strip()}"


def parse(text: str) -> tuple[str, str]:
    blocks = BLOCK.findall(text)
    if blocks and blocks[0].strip():
        return "command", blocks[0].strip("\n")
    lines = [line.strip().strip("*`# .") for line in text.splitlines()]
    ends = [LAST_LINES[line] for line in lines if line in LAST_LINES]
    return (ends[-1], "") if ends else ("malformed", "")


@dataclass(frozen=True)
class Heredoc:
    tabs: bool
    end: str
    joins: bool
    sure: bool


@dataclass
class Quotes:
    sign: str = ""
    clear: bool = True


def heredocs(line: str, quotes: Quotes) -> list[Heredoc] | None:
    found, skip = [], 0
    for place, sign in enumerate(line):
        if place < skip:
            continue
        if quotes.sign != "'" and QUOTES_NOT_CLEAR.match(line, place):
            quotes.sign, quotes.clear = "", False
        if quotes.clear and sign == "\\" and quotes.sign != "'":
            skip = place + 2
        elif quotes.clear and sign in "'\"" and quotes.sign in ("", sign):
            quotes.sign = "" if quotes.sign else sign
        elif not quotes.sign and (start := HEREDOC.match(line, place)):
            if start[2] is None:
                return None
            end = "".join("".join(part) for part in WORD_PART.findall(start[2]))
            found.append(Heredoc(bool(start[1]), end, end == start[2], quotes.clear))
            skip = place + 2
    return None if found and quotes.sign else found


def fixed_length(command: str) -> int | None:
    quotes, waiting = Quotes(), []
    fixed, place, joined = 0, 0, False
    for line in command.split("\n"):
        place += len(line) + 1
        if not waiting:
            waiting = heredocs(line, quotes)
            if waiting is None:
                return None
            continue
        first, fixed = waiting[0], place - 1
        if not first.sure and HEREDOC.search(line):
            return None
        if not joined and (line.lstrip("\t") if first.tabs else line) == first.end:
            waiting.pop(0)
        else:
            joined = first.joins and bool(ODD_BACKSLASHES.search(line))
    assert 0 <= fixed <= len(command)
    return None if waiting or quotes.sign else fixed


def strip_closing_tags(command: str) -> tuple[str, int]:
    fixed = fixed_length(command)
    if fixed is None:
        return command, 0
    kept, removed = command, 0
    for _ in range(TAGS_MAX):
        tag = CLOSING_TAG.search(kept)
        if tag is None or tag.start(1) < fixed:
            break
        kept, removed = kept[: max(tag.start(), fixed)], removed + 1
        if not kept.strip():
            return command, 0
    return kept, removed


async def play(
    chat: Chat,
    execute: Callable[[str], Awaitable[Outcome]],
    snapshot: Callable[[int], Awaitable[str]],
    record: Record,
    steps_max: int,
    strip_tags: bool = False,
) -> None:
    assert 0 < steps_max <= STEPS_MAX
    assert len(record.history) == 2 * record.first_step + 1, "a state ends with a user message"
    for index in range(record.first_step + 1, record.first_step + steps_max + 1):
        reply = await chat.ask(record.history[-1])
        tokens = (reply.input_tokens, reply.cached_tokens, reply.output_tokens)
        record.calls.append(Call(reply.message, *tokens, asdict(reply.signs)))
        record.history.append(reply.text)
        kind, command = parse(reply.text)
        if kind in LAST_LINES.values():
            record.outcome = kind
            break
        removed = 0 if strip_tags else None
        if strip_tags and kind == "command":
            command, removed = strip_closing_tags(command)
        result = await execute(command) if kind == "command" else None
        observation = render(result) if result else REMINDER
        image = await snapshot(index)
        code, stopped = (result.code, result.stopped) if result else (None, "")
        record.steps.append(
            Step(index, reply.text, command, code, stopped, observation, image, removed)
        )
        record.history.append(observation)
    else:
        record.outcome = "cap"
    assert record.outcome in ("done", "quit", "cap")
    assert len(record.history) == 2 * (record.first_step + len(record.calls)) + (
        record.outcome == "cap"
    )
