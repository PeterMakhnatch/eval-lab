from pathlib import Path

from midgame.play import first_message

TEAM_FILE = Path(__file__).with_name("team.txt")
EARLIER = (
    "\n\n## Earlier work\nEarlier agents worked on this task in this checkout."
    " If it is a git checkout, `git status` and `git diff` show their changes."
)
BUDGET = (
    "\n\n## Budget\nYou have at most {most} commands, and a reply without a command uses one of them."
    " Each command result ends with the count that you have used."
)


def opening(instruction: str, others: int, queue: bool, turn: int, budget: int | None) -> str:
    assert others >= 0 and turn >= 1 and (budget is None or budget > 0)
    text = first_message(instruction)
    if queue:
        team = TEAM_FILE.read_text(encoding="utf-8").rstrip("\n")
        text += team.format(others=others, units="units")
    if turn > 1:
        text += EARLIER
    if budget is not None:
        text += BUDGET.format(most=budget)
    return text


def with_count(text: str, used: int, most: int) -> str:
    assert 0 < used <= most
    return text.removesuffix("\n") + f"\n[command {used} of {most}]"
