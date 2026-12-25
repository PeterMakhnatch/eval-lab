from dataclasses import dataclass, field
from typing import Any

from midgame.play import Record
from midgame.shell import Outcome

TOKENS = ("input_tokens", "cached_tokens", "output_tokens")


def told(error: BaseException) -> str:
    return f"{type(error).__name__}: {str(error)[:300]}"


@dataclass
class Seat:
    name: str
    model: str
    chat: Any
    record: Record
    slot: int = 0
    turn: int = 1
    ending: str = "open"
    error: Exception | None = None
    steps: list[dict] = field(default_factory=list)
    asked_at: list[float] = field(default_factory=list)
    started_at: float = 0.0
    ended_at: float = 0.0
    empty_replies: list[int] = field(default_factory=list)
    blocks: list[int] = field(default_factory=list)
    dropped: list[int] = field(default_factory=list)
    plan: list[str] = field(default_factory=list)
    strip_tags: bool = False
    tags: list[int] = field(default_factory=list)
    batch: list[tuple[str, Outcome]] = field(default_factory=list)
    completes: list[dict] | None = None
    lost_patches: list[str] = field(default_factory=list)
    fixed: int = 0
    resumed_from: dict[str, str] | None = None
    released: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def nudges(self) -> int:
        return sum(row["nudged"] for row in self.completes or ())

    def tag_count(self, place: int) -> dict:
        return {"tags_removed": self.tags[place]} if self.strip_tags else {}

    def tag_total(self) -> dict:
        found = [step["tags_removed"] for step in self.steps] if self.strip_tags else None
        return {} if found is None else {"tags_removed": sum(found)}

    def start_row(self) -> dict:
        if not self.resumed_from:
            return {}
        first = self.record.calls[0] if self.record.calls else None
        spent = {name: getattr(first, name) for name in TOKENS} if first else None
        attempts = min(len(self.asked_at), 1)
        attempts += sum(resume["call"] == 1 for resume in self.chat.resumes)
        found = {"resumed_from": self.resumed_from, "first_call_tokens": spent}
        return {**found, "first_call_attempts": attempts}

    def as_dict(self) -> dict:
        extra = [count for count in self.dropped if count]
        return {
            "seat": self.name,
            "slot": self.slot,
            "turn": self.turn,
            "model": self.model,
            "ending": self.ending,
            "error": told(self.error) if self.error else None,
            "service_ending": self.record.ending,
            "asks": len(self.asked_at),
            "calls": len(self.record.calls),
            "tokens": {name: self.record.tokens(name) for name in TOKENS},
            **self.start_row(),
            "resumes": self.chat.resumes,
            "empty_replies": self.empty_replies,
            "extra_blocks": {"replies": len(extra), "blocks": sum(extra)},
            "commands_run": len(self.steps),
            **self.tag_total(),
            "models_seen": self.chat.models_seen,
            **({} if self.completes is None else {"completes": self.completes}),
            "asked_at": self.asked_at,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "claims_given_back": self.released,
            "problems": [*self.problems, *self.lost_patches],
            "steps": self.steps,
        }
