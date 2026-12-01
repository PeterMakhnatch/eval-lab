from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from .codec import Reject, clean_str, json_safe


class InboxStore:
    def __init__(
        self,
        seats: Sequence[str],
        *,
        max_messages: int = 256,
        max_msg_chars: int = 2000,
        max_msg_bytes: int = 4096,
        max_board_bytes: int = 262_144,
        max_dms: int = 256,
        max_dm_chars: int = 2000,
        max_dm_bytes: int = 262_144,
        max_notices: int = 256,
        max_wait_sec: float = 60.0,
    ) -> None:
        assert isinstance(seats, Sequence) and not isinstance(seats, (str, bytes))
        assert len(seats) <= 4096 and len(set(seats)) == len(seats)
        assert all(isinstance(seat, str) and clean_str(seat, 64) == seat for seat in seats)
        limits = (max_messages, max_msg_chars, max_msg_bytes, max_board_bytes, max_dms, max_dm_chars, max_dm_bytes, max_notices)
        assert all(isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1 for limit in limits)
        assert isinstance(max_wait_sec, (int, float)) and not isinstance(max_wait_sec, bool)
        assert math.isfinite(max_wait_sec) and max_wait_sec >= 0
        self.seats = list(seats)
        self.max_messages, self.max_msg_chars = max_messages, max_msg_chars
        self.max_msg_bytes, self.max_board_bytes = max_msg_bytes, max_board_bytes
        self.max_dms, self.max_dm_chars, self.max_dm_bytes = max_dms, max_dm_chars, max_dm_bytes
        self.max_notices, self.max_wait_sec = max_notices, float(max_wait_sec)
        self.epoch, self.state_version = 1, 1
        self.messages: list[dict[str, Any]] = []
        self.dms: list[dict[str, Any]] = []
        self.notices: list[dict[str, Any]] = []
        self.board_bytes, self.dm_bytes = 0, 0
        self.read_cursor = dict.fromkeys(self.seats, 0)
        self.dm_cursor = dict.fromkeys(self.seats, 0)
        self.notice_cursor = dict.fromkeys(self.seats, 0)

    def _clean_text_payload(self, body: Mapping[str, Any], max_chars: int, max_bytes: int) -> tuple[str, int]:
        text = clean_str(body.get("text"), max_chars)
        if text is None:
            raise Reject(400, "invalid_text")
        raw_len = len(text.encode("utf-8"))
        if raw_len > max_bytes:
            raise Reject(400, "message_too_large")
        return text, raw_len

    def post_msg(self, seat: str, body: Mapping[str, Any], tick: int) -> dict[str, Any]:
        assert seat in self.read_cursor and isinstance(tick, int) and not isinstance(tick, bool)
        text, raw_len = self._clean_text_payload(body, self.max_msg_chars, self.max_msg_bytes)
        if len(self.messages) >= self.max_messages or self.board_bytes + raw_len > self.max_board_bytes:
            raise Reject(429, "channel_full")
        msg = {"id": len(self.messages) + 1, "from": seat, "text": text, "epoch": self.epoch, "logical_tick": tick}
        self.messages.append(msg)
        self.board_bytes += raw_len
        assert len(self.messages) <= self.max_messages and self.board_bytes <= self.max_board_bytes
        return dict(msg)

    def read_msgs(self, seat: str, since: int, tick: int) -> dict[str, Any]:
        assert seat in self.read_cursor and isinstance(since, int) and not isinstance(since, bool)
        assert isinstance(tick, int) and not isinstance(tick, bool)
        cur = self.read_cursor[seat]
        if since <= cur and self.messages:
            self.read_cursor[seat] = max(cur, self.messages[-1]["id"])
        return {
            "messages": [dict(msg) for msg in self.messages if msg["id"] > since],
            "read_cursor": self.read_cursor[seat],
            "unread_count": self.unread_board(seat),
            "logical_tick": tick,
        }

    def post_dm(self, seat: str, body: Mapping[str, Any], tick: int) -> dict[str, Any]:
        assert seat in self.dm_cursor and isinstance(tick, int) and not isinstance(tick, bool)
        to_seat = clean_str(body.get("to"), 64)
        if to_seat is None or to_seat not in self.seats or to_seat == seat:
            raise Reject(400, "invalid_recipient")
        text, raw_len = self._clean_text_payload(body, self.max_dm_chars, self.max_dm_bytes)
        if len(self.dms) >= self.max_dms or self.dm_bytes + raw_len > self.max_dm_bytes:
            raise Reject(429, "dm_channel_full")
        dm = {"id": len(self.dms) + 1, "from": seat, "to": to_seat, "text": text, "epoch": self.epoch, "logical_tick": tick}
        self.dms.append(dm)
        self.dm_bytes += raw_len
        assert len(self.dms) <= self.max_dms and self.dm_bytes <= self.max_dm_bytes
        return dict(dm)

    def read_dms(self, seat: str, since: int, tick: int) -> dict[str, Any]:
        assert seat in self.dm_cursor and isinstance(since, int) and not isinstance(since, bool)
        assert isinstance(tick, int) and not isinstance(tick, bool)
        cur = self.dm_cursor[seat]
        incoming = [dict(dm) for dm in self.dms if dm["to"] == seat and dm["id"] > since]
        if since <= cur and (all_to_me := [dm["id"] for dm in self.dms if dm["to"] == seat]):
            self.dm_cursor[seat] = max(cur, all_to_me[-1])
        return {
            "dms": incoming,
            "dm_cursor": self.dm_cursor[seat],
            "unread_dms": self.unread_dms(seat),
            "logical_tick": tick,
        }

    def add_notice(
        self,
        text: str,
        tick: int,
        *,
        kind: str = "system",
        from_actor: str = "system",
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        assert isinstance(tick, int) and not isinstance(tick, bool)
        clean_text = clean_str(text, 2000)
        assert clean_text is not None
        if len(self.notices) >= self.max_notices:
            return None
        notice = {
            "id": len(self.notices) + 1,
            "from": from_actor,
            "kind": kind,
            "text": clean_text,
            "epoch": self.epoch,
            "state_version": self.state_version,
            "logical_tick": tick,
        }
        if extra:
            notice.update(json_safe(extra))
        self.notices.append(notice)
        assert len(self.notices) <= self.max_notices
        return dict(notice)

    def read_notices(self, seat: str, since: int, tick: int) -> dict[str, Any]:
        assert seat in self.notice_cursor and isinstance(since, int) and not isinstance(since, bool)
        assert isinstance(tick, int) and not isinstance(tick, bool)
        cur = self.notice_cursor[seat]
        if since <= cur and self.notices:
            self.notice_cursor[seat] = max(cur, self.notices[-1]["id"])
        return {
            "notices": [dict(notice) for notice in self.notices if notice["id"] > since],
            "epoch": self.epoch,
            "state_version": self.state_version,
            "notice_cursor": self.notice_cursor[seat],
            "logical_tick": tick,
        }

    def read_inbox(self, seat: str, tick: int) -> dict[str, Any]:
        assert seat in self.read_cursor and isinstance(tick, int) and not isinstance(tick, bool)
        board_new = [dict(msg) for msg in self.messages if msg["id"] > self.read_cursor[seat]]
        if self.messages:
            self.read_cursor[seat] = max(self.read_cursor[seat], self.messages[-1]["id"])
        dm_new = [dict(dm) for dm in self.dms if dm["to"] == seat and dm["id"] > self.dm_cursor[seat]]
        if my_dms := [dm["id"] for dm in self.dms if dm["to"] == seat]:
            self.dm_cursor[seat] = max(self.dm_cursor[seat], my_dms[-1])
        notices_new = [dict(notice) for notice in self.notices if notice["id"] > self.notice_cursor[seat]]
        if self.notices:
            self.notice_cursor[seat] = max(self.notice_cursor[seat], self.notices[-1]["id"])
        return {
            "you": seat,
            "epoch": self.epoch,
            "state_version": self.state_version,
            "messages": board_new,
            "dms": dm_new,
            "notices": notices_new,
            "cursors": {"board": self.read_cursor[seat], "dm": self.dm_cursor[seat], "notice": self.notice_cursor[seat]},
            "logical_tick": tick,
        }

    def unread_board(self, seat: str) -> int:
        assert seat in self.read_cursor
        return sum(1 for msg in self.messages if msg["id"] > self.read_cursor[seat] and msg["from"] != seat)

    def unread_dms(self, seat: str) -> int:
        assert seat in self.dm_cursor
        return sum(1 for dm in self.dms if dm["to"] == seat and dm["id"] > self.dm_cursor[seat])

    def unread_notices(self, seat: str) -> int:
        assert seat in self.notice_cursor
        return sum(1 for notice in self.notices if notice["id"] > self.notice_cursor[seat])

    def unread_count(self, seat: str) -> int:
        return self.unread_board(seat) + self.unread_dms(seat) + self.unread_notices(seat)

    def has_pending(self, seat: str, stream: str, since: int) -> bool:
        assert seat in self.read_cursor and stream in ("board", "dm", "notice", "inbox")
        if stream == "board":
            return any(msg["id"] > since for msg in self.messages)
        if stream == "dm":
            return any(dm["to"] == seat and dm["id"] > since for dm in self.dms)
        if stream == "notice":
            return any(notice["id"] > since for notice in self.notices)
        return any(msg["id"] > self.read_cursor[seat] for msg in self.messages) or any(
            dm["to"] == seat and dm["id"] > self.dm_cursor[seat] for dm in self.dms
        ) or any(notice["id"] > self.notice_cursor[seat] for notice in self.notices)

    def parse_wait(self, raw: str | None) -> float:
        if raw is None:
            return 0.0
        if not isinstance(raw, str) or not raw or len(raw) > 16:
            raise Reject(400, "invalid_wait_seconds")
        try:
            value = float(raw)
        except ValueError:
            raise Reject(400, "invalid_wait_seconds") from None
        if not math.isfinite(value) or value < 0:
            raise Reject(400, "invalid_wait_seconds")
        return min(value, self.max_wait_sec)

    def wait_deadline(self, seat: str, stream: str, since: int, now: float, raw_wait: str | None) -> float | None:
        try:
            wait = self.parse_wait(raw_wait)
        except Reject:
            return None
        if wait == 0 or self.has_pending(seat, stream, since):
            return None
        return round(now + wait, 6)

    def snapshot(self) -> dict[str, Any]:
        return json_safe({
            "epoch": self.epoch,
            "state_version": self.state_version,
            "messages": self.messages,
            "dms": self.dms,
            "notices": self.notices,
            "read_cursor": self.read_cursor,
            "dm_cursor": self.dm_cursor,
            "notice_cursor": self.notice_cursor,
            "board_bytes": self.board_bytes,
            "dm_bytes": self.dm_bytes,
        })
