from typing import Any

from midgame.chat import Reply
from mixswarm.harbor_agent import SwarmAgent


class DoneChat:
    def __init__(self) -> None:
        self.calls, self.quota_used = 0, None
        self.resumes: list[dict] = []
        self.models_seen: list[str] = []

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def ending(self) -> None:
        return None

    async def ask(self, text: str) -> Reply:
        assert text
        self.calls += 1
        return Reply("TASK COMPLETE", f"grade-{self.calls}", 0, 0, 0)


class GradeSwarm(SwarmAgent):
    def make_chat(self, seat: int, model: str, session: str) -> Any:
        return DoneChat()
