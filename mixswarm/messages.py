from pathlib import Path

from midgame.play import LAST_LINES, REMINDER, SYSTEM, first_message, render
from midgame.shell import Outcome

TEAM_FILE = Path(__file__).with_name("team.txt")
EARLIER = (
    "\n\n## Earlier work\nEarlier agents worked on this task in this checkout."
    " If it is a git checkout, `git status` and `git diff` show their changes."
)
EARLIER_LEFT = (
    "\n\n## Earlier work\nAnother agent worked on this task in this checkout and said that the task"
    " is complete. It is not complete: bugs are left in the library. If it is a git checkout,"
    " `git status` and `git diff` show its changes."
)
QUEUE_FROM = " The work queue is the shared to-do list:"
QUEUE_TO = "Do not edit a file another agent has claimed unless you have to, and re-read"
READ_AGAIN = "\nRe-read"
BUDGET = "\n\n## Budget\nYou have at most {most} commands, and a reply without a command uses one of them."
COUNT_ALONE = " Each command result ends with the count that you have used."
COUNT_SEVERAL = (
    " Each block that runs uses a command."
    " Each message with results ends with the count that you have used."
)
COMPLETE = "TASK COMPLETE"
NUDGE = (
    "You said that the task is complete. You can go on with the task with the commands that you"
    " have left. If you are sure that nothing more can be done, say TASK COMPLETE again."
)
NUDGE_LEFT = (
    "You said that the task is complete. It is not complete: bugs are left in the library."
    " Go on with the task. If you are sure that nothing more can be done, say TASK COMPLETE again."
)
ONE_COMMAND = "Then give exactly one command in a block:"
UP_TO = (
    "Then give your command in a block. A reply can hold up to {most} such blocks;"
    " they run in order, and you see all their results together:"
)
ONE_BLOCK, A_BLOCK = "give exactly one ```bash block", "give a ```bash block"
EXTRA = (
    "Note: your reply had {blocks} command blocks. Only the first one ran; the others were dropped."
    " Give exactly one command block in each reply."
)
DROPPED = (
    "Note: your reply had {blocks} command blocks. The first {ran} ran; the others were dropped."
)


def changed(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, f"the text of midgame changed: {old!r} is not there 1 time"
    return text.replace(old, new)


def system_text(blocks: int) -> str:
    assert blocks >= 1
    return SYSTEM if blocks == 1 else changed(SYSTEM, ONE_COMMAND, UP_TO.format(most=blocks))


def reminder(blocks: int) -> str:
    assert blocks >= 1
    return REMINDER if blocks == 1 else changed(REMINDER, ONE_BLOCK, A_BLOCK)


def team_text(others: int, queue: bool) -> str:
    team = TEAM_FILE.read_text(encoding="utf-8").rstrip("\n")
    if queue:
        return team.format(others=others, units="units")
    assert others > 0
    head, start, rest = team.partition(QUEUE_FROM)
    _, end, tail = rest.partition(QUEUE_TO)
    assert start and end and tail, "the team text changed"
    return (head + READ_AGAIN + tail).format(others=others)


def opening(
    instruction: str,
    others: int,
    queue: bool,
    turn: int,
    budget: int | None,
    blocks: int,
    teammates: bool,
    earlier: bool,
) -> str:
    assert blocks >= 1
    assert others >= 0 and turn >= 1 and (budget is None or budget > 0)
    text = first_message(instruction)
    if queue or (teammates and others):
        text += team_text(others, queue)
    if turn > 1:
        text += EARLIER
    elif earlier:
        text += EARLIER_LEFT
    if budget is not None:
        text += BUDGET.format(most=budget) + (COUNT_SEVERAL if blocks > 1 else COUNT_ALONE)
    return text


def nudge(used: int, most: int, told: bool, left: bool) -> str:
    text = NUDGE_LEFT if left else NUDGE
    assert LAST_LINES[COMPLETE] == "done" and text.count(COMPLETE) == SYSTEM.count(COMPLETE) == 1
    return with_count(text, used, most) if told else text


def several(outcomes: list[Outcome], blocks: int) -> str:
    assert 0 < len(outcomes) <= blocks
    parts = [
        f"Command {place} of {blocks} in your reply:\n" + render(outcome).removesuffix("\n")
        for place, outcome in enumerate(outcomes, 1)
    ]
    return "\n\n".join(parts)


def with_note(text: str, blocks: int, ran: int) -> str:
    assert 0 < ran < blocks
    note = EXTRA if ran == 1 else DROPPED
    return text.removesuffix("\n") + "\n" + note.format(blocks=blocks, ran=ran)


def with_count(text: str, used: int, most: int) -> str:
    assert 0 <= used <= most
    return text.removesuffix("\n") + f"\n[command {used} of {most}]"
