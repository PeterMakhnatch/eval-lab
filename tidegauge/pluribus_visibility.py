from __future__ import annotations

from collections import Counter
from typing import Any

from tidegauge import render

Row = dict[str, Any]
Query = tuple[int, int, int, int]
LIMIT = (
    "Numbers start at 1. Count all messages in the round, including scripted messages. "
    "Visible means the earlier message was in the later prompt snapshot. It cannot establish use."
)


def requests(raw: list[list[int]] | None, count: int) -> dict[int, list[Query]]:
    result: dict[int, list[Query]] = {}
    if raw is None:
        return result
    if not 1 <= len(raw) <= 32:
        raise ValueError("expected 1 to 32 visibility queries")
    for row, turn, src, dst in raw:
        if not (1 <= row <= count and 1 <= turn <= 16 and 1 <= src < dst <= 50000):
            raise ValueError("invalid index row, round or message order")
        values = result.setdefault(row, [])
        query = row, turn, src, dst
        if query in values:
            raise ValueError("repeated visibility query")
        values.append(query)
    return result


def _need(ok: object) -> None:
    if not ok:
        raise ValueError("inconsistent prompt snapshot")


def _round(game: Row, turn: int, sync: bool) -> list[Row]:
    actors = {p["name"]: i for i, p in enumerate(game["players"], 1)}
    scripts = {p["name"] for p in game["players"] if p["model"].startswith("programmatic/")}
    last: dict[str, int] = {}
    sends: Counter[str] = Counter()
    rows: list[Row] = []
    start = -1
    for event, rec in enumerate(game["events"], 1):
        if rec["round"] != turn:
            continue
        if rec["type"] == "round_start" and rec["phase"] == "communication":
            start = rec["t"]
        if rec["type"] != "message_sent":
            continue
        actor = rec["sender"]
        seen, prompt, end = rec["latest_visible_message"], rec["prompt_t"], rec["t"]
        _need(actor in actors and type(seen) is int and type(prompt) is int)
        _need(0 <= start <= prompt <= end and last.get(actor, 0) <= seen <= len(rows))
        _need(seen == 0 or rows[seen - 1]["t"] <= prompt)
        _need(seen == len(rows) or rows[seen]["t"] >= prompt)
        if sync and seen < len(rows):
            _need(rows[-1]["latest_visible_message"] == seen and rows[-1]["t"] == end)
        last[actor] = len(rows) + 1
        sends[actor] += 1
        rows.append(dict(event=event, message=len(rows) + 1, seat=actors[actor], send=sends[actor],
                         scripted=actor in scripts, latest_visible_message=seen, prompt_t=prompt, t=end))
    return rows


def trace(game: Row, queries: list[Query]) -> list[Row]:
    assert 1 <= len(queries) <= 32
    protocol = game["settings"]["communication_protocol"]
    _need(protocol in ("sync_rounds", "async"))
    sync = protocol == "sync_rounds"
    cache: dict[int, list[Row]] = {}
    answer = []
    for row, turn, src, dst in queries:
        if turn not in cache:
            cache[turn] = _round(game, turn, sync)
        messages = cache[turn]
        _need(1 <= src < dst <= len(messages))
        source, target = messages[src - 1], messages[dst - 1]
        _need(not target["scripted"])
        seen = target["latest_visible_message"]
        visible = src <= seen
        state = "visible" if visible else "same_batch" if sync else "after_snapshot"
        gap = dst - 1 - seen
        assert gap >= 0 and (gap > 0 or visible)
        answer.append(dict(index_row=row, round=turn, protocol=protocol, source=source, target=target,
                           visible=visible, state=state, row_gap=gap, intervening=0 if sync else gap))
    return answer


def text(items: list[Row]) -> str:
    rows = []
    for item in items:
        a, b = item["source"], item["target"]
        rows.append([item["index_row"], item["round"], item["protocol"], a["message"], b["message"],
                     b["latest_visible_message"], item["state"], item["intervening"]])
    table = render.table(["Row", "Round", "Protocol", "Earlier", "Later", "Saw through", "Earlier message", "In flight"],
                         rows, right=(0, 1, 3, 4, 5, 7))
    return "\n".join([table, "", LIMIT, "Messages published together in a sync batch do not count as in flight."])
