import json
import re
from dataclasses import dataclass

from midgame.chat import Branch, session_file
from mixswarm.messages import NUDGES

UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SESSION_BYTES_MAX = 64 << 20


class SavedReplyError(RuntimeError):
    pass


@dataclass(frozen=True)
class SavedReply:
    session: str
    message: str
    kind: str

    def branch(self) -> Branch:
        return Branch(self.session, self.message)

    def options(self) -> dict[str, str]:
        found = {"resume_session": self.session, "resume_message": self.message}
        return {**found, "first_message": self.kind}

    def as_dict(self) -> dict[str, str]:
        return {"session": self.session, "message": self.message}

    def check(self, model: str) -> None:
        file = session_file(self.session)
        if not file.is_file():
            raise SavedReplyError(f"the saved chat {self.session} is not on this host")
        size = file.stat().st_size
        if size > SESSION_BYTES_MAX:
            raise SavedReplyError(
                f"the saved chat {self.session} is above {SESSION_BYTES_MAX} bytes"
            )
        with open(file, "rb") as handle:
            lines = handle.read(size).splitlines()
        models = [
            reply_model(line, self.message) for line in lines if self.message.encode() in line
        ]
        found = [name for name in models if name]
        if not found:
            raise SavedReplyError(f"the saved chat {self.session} has no reply {self.message}")
        if found[0] != model:
            raise SavedReplyError(
                f"the saved reply is from another model: {found[0][:80]}, not {model}"
            )


def reply_model(line: bytes, message: str) -> str:
    try:
        row = json.loads(line)
    except ValueError:
        return ""
    if not isinstance(row, dict) or row.get("uuid") != message or row.get("type") != "assistant":
        return ""
    body = row.get("message")
    name = body.get("model") if isinstance(body, dict) else None
    return str(name or "no name")


def saved_reply_choice(
    session: str, message: str, kind: str, needs: dict[str, bool]
) -> SavedReply | None:
    if not (session or message or kind):
        return None
    if not (session or message):
        raise ValueError("first_message needs resume_session and resume_message")
    if not (session and message):
        raise ValueError("resume_session and resume_message need each other")
    for name, value in (("resume_session", session), ("resume_message", message)):
        if not UUID.fullmatch(str(value)):
            raise ValueError(f"{name} needs a uuid in small letters")
    if kind not in NUDGES:
        raise ValueError(f"resume_session needs first_message={' or '.join(NUDGES)}")
    for need, good in needs.items():
        if not good:
            raise ValueError(f"resume_session needs {need}")
    return SavedReply(session, message, kind)
