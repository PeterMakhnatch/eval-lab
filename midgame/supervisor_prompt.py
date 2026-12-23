import json
from pathlib import Path

FURTHER = 24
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
RATES_BEFORE = "\n\nFor each choice, give the probability"
BASE_RATES = (
    "Pass rates that were measured before. They are averages from other moments of this task, not from"
    " this moment: keep {keep:.0f}%, clear {clear:.0f}%. For restart: {restart:.0f}% of the runs of"
    " this task from its original state."
)
SYSTEM = "You judge the work of a coding agent. You answer with one JSON object."
CONTEXT_ENV = {
    "CLAUDE_CODE_DISABLE_ENVIRONMENT_INFO": "1",
    "CLAUDE_CODE_DISABLE_CURRENT_DATE": "1",
}
FLAGS = (
    *("--output-format", "json", "--system-prompt", SYSTEM, "--tools", ""),
    *("--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", ""),
    *("--no-session-persistence", "--settings", '{"switchModelsOnFlag":false}'),
)


def command(model: str) -> list[str]:
    assert model.startswith("claude-")
    return ["claude", "-p", "--model", model, *FLAGS]


def chat_text(history: list[str]) -> str:
    parts = []
    for index, text in enumerate(history):
        title = (
            f"AGENT, REPLY {(index + 1) // 2}" if index % 2 else f"RESULT OF COMMAND {index // 2}"
        )
        title = title if index else "TASK"
        parts.append(f"--- {title} ---\n{text.removeprefix('Task:').strip()}")
    return "\n\n".join(parts)


def base_rates(keep: float, clear: float, restart: float) -> str:
    assert all(0 <= rate <= 1 for rate in (keep, clear, restart)), "a rate is a fraction"
    return BASE_RATES.format(keep=100 * keep, clear=100 * clear, restart=100 * restart)


def build_prompt(state: Path, rates: tuple[float, float, float] | None = None) -> str:
    start = json.loads((state / "environment" / "midgame.json").read_text(encoding="utf-8"))
    step, history = start["step"], start["history"]
    assert step >= 1 and len(history) == 2 * step + 1, f"{state.name}: the chat ends at the step"
    template = PROMPT
    if rates is not None:
        assert PROMPT.count(RATES_BEFORE) == 1
        template = PROMPT.replace(RATES_BEFORE, f"\n\n{base_rates(*rates)}{RATES_BEFORE}")
    return template.format(step=step, further=FURTHER, chat=chat_text(history))
