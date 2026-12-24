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
    r"""(?<!<)<<(?!<)(?:(-?)[ \t]*(?![0-9])((?:'[^'\n]*'|"[^"\\\n$`]*"|\\.|[\w.+-])+)(?=[\s;&|<>()]|\Z))?"""
)
WORD_PART = re.compile(r"""'([^']*)'|"([^"]*)"|\\(.)|([^'"\\])""")
NOT_UNDERSTOOD = re.compile(r"""[`#]|\$[\[({'"]|\(\(|[<>]\(|\\<|\blet\s""")
ODD_BACKSLASHES = re.compile(r"(?<!\\)(?:\\\\)*\\\Z")
BLANKS = (" ", "\t")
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
    input_tokens: int | None
    cached_tokens: int | None
    output_tokens: int | None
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
    cleanup_problem: str | None = None

    def tokens(self, name: str) -> int | None:
        counts = [getattr(call, name) for call in self.calls]
        return None if None in counts else sum(counts)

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


def heredocs(line: str, quote: str) -> tuple[list[Heredoc], str] | None:
    found, skip = [], 0
    for place, sign in enumerate(line):
        if place < skip:
            continue
        if quote != "'" and NOT_UNDERSTOOD.match(line, place):
            return None
        if sign == "\\" and quote != "'":
            skip = place + 2
        elif sign in "'\"" and quote in ("", sign):
            quote = "" if quote else sign
        elif not quote and (start := HEREDOC.match(line, place)):
            if start[2] is None:
                return None
            end = "".join("".join(part) for part in WORD_PART.findall(start[2]))
            found.append(Heredoc(bool(start[1]), end, end == start[2]))
            skip = place + 2
    continued = quote != "'" and ODD_BACKSLASHES.search(line)
    if continued and (found or not line[:-1].endswith(BLANKS)):
        return None
    return None if found and quote else (found, quote)


def fixed_length(command: str) -> int | None:
    waiting: list[Heredoc] = []
    fixed, place, quote, joined = 0, 0, "", False
    for line in command.split("\n"):
        place += len(line) + 1
        if not waiting:
            understood = heredocs(line, quote)
            if understood is None:
                return None
            waiting, quote = understood
            continue
        first, fixed = waiting[0], place - 1
        text = line.lstrip("\t") if first.tabs else line
        joins = first.joins and bool(ODD_BACKSLASHES.search(line))
        if joins and not joined and first.end.startswith(text[:-1]):
            return None
        if not joined and text == first.end:
            waiting.pop(0)
        joined = joins
    assert 0 <= fixed <= len(command)
    return None if waiting or quote else fixed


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
