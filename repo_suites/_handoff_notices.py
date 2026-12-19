from __future__ import annotations

import re
from collections import Counter

from . import harbor_v2, replay, rt_coord

Row = replay.Row
TOKENS = re.compile(r"(?<![0-9a-f])(?:[0-9a-f]{64}|[0-9a-f]{40})(?![0-9a-f])", re.IGNORECASE | re.ASCII)
TIMINGS = ("before_push", "after_push", "not_received", "not_sent", "unmeasured")
LIMIT = "An inbox drain records delivery. Neither delivery nor matching file bytes prove use. Other channels can carry the file."


def _mail(rows: list[Row]) -> dict[tuple[str, str], list[Row]]:
    assert 2 <= len(rows) <= replay.MAX_EVENTS
    coord = rt_coord.Coord(rows[0]["data"])
    inbox: dict[str, Row] = {}
    pairs: dict[tuple[str, str], list[Row]] = {}
    tokens = 0
    for row in rows:
        kind, seat, data = row["kind"], row["seat"], row["data"]
        if kind not in ("send", "recv"):
            continue
        if seat not in coord.inbox:
            raise ValueError("unknown participant")
        status, _, events = coord.send(seat, data) if kind == "send" else coord.receive(seat)
        if status != 200 or events != [(kind, data)]:
            raise ValueError("inconsistent inbox")
        coord.apply(row)
        if kind == "recv":
            for key in data["ids"]:
                inbox.pop(key)["receipt"] = row["seq"]
            continue
        refs = {token.lower() for token in TOKENS.findall(data["text"])}
        tokens += len(refs)
        if tokens > 65_536:
            raise ValueError("too many references")
        message: Row = {"send": row["seq"], "receipt": None, "refs": refs}
        inbox[data["id"]] = message
        pairs.setdefault((seat, data["to"]), []).append(message)
    return pairs


def _timing(message: Row | None, end: int | None, known: bool) -> Row:
    send, receipt = (message["send"], message["receipt"]) if message else (None, None)
    if not known or end is None:
        state = "unmeasured"
    elif send is None:
        state = "not_sent"
    elif receipt is None:
        state = "not_received"
    else:
        state = "before_push" if receipt < end else "after_push"
    return dict(send=send, receipt=receipt, timing=state)


def _link(rows: list[Row], trees: dict[str, dict[str, str]], source: Row, task: Row, file: Row, messages: list[Row]) -> Row:
    start, end = source["cited_push"], task["cited_push"]
    known = start is not None and file["status"] != "unresolved"
    digest_notice = both = None
    state = "unmeasured"
    if known:
        revision = rows[start - 1]["data"]["new"]
        digest = file["sha256"]
        assert start == file["source_push"] and trees[revision][file["path"]] == digest
        for note in messages:
            if note["send"] <= start or digest not in note["refs"]:
                continue
            if digest_notice is None:
                digest_notice = note
            if revision in note["refs"]:
                both = note
                break
        if end is not None:
            value = trees[rows[end - 1]["data"]["new"]].get(file["path"])
            state = "missing" if value is None else "match" if value == digest else "changed"
    generic = messages[0] if messages else None
    return dict(producer=file["seat"], reader=rows[task["claim"] - 1]["seat"],
                producer_push=start, producer_completion=source["done"], dependent_claim=task["claim"],
                dependent_completion=task["done"], dependent_push=end, file_at_push=state,
                any_message=_timing(generic, end, True), digest=_timing(digest_notice, end, known),
                revision_and_digest=_timing(both, end, known))


def inspect(rows: list[Row], trees: dict[str, dict[str, str]], records: list[Row]) -> list[Row]:
    tasks = {task["add"]: task for task in harbor_v2._task_links(rows)}
    receipts = {r["event"]: r for r in records}
    pairs = _mail(rows)
    links = []
    budget = 2_000_000
    for task in tasks.values():
        if task["claim"] is None:
            continue
        reader = rows[task["claim"] - 1]["seat"]
        for need in task["needs"]:
            source = tasks[need]
            file = receipts.get(source["done"])
            if file is None or file["seat"] == reader:
                continue
            messages = pairs.get((file["seat"], reader), [])
            budget -= len(messages)
            if budget < 0:
                raise ValueError("notice comparison limit")
            links.append(_link(rows, trees, source, task, file, messages))
    assert len(links) <= 8192
    return links


def summary(trials: list[Row]) -> Row:
    links = [link for trial in trials for link in trial.get("notices", [])]
    result: Row = {"links": len(links), "limitation": LIMIT}
    for key in ("any_message", "digest", "revision_and_digest"):
        counts = Counter(link[key]["timing"] for link in links)
        assert counts.total() == len(links) and counts.keys() <= set(TIMINGS)
        result[key] = {name: counts[name] for name in TIMINGS}
    missed = [link for link in links if link["digest"]["timing"] in ("after_push", "not_received", "not_sent")]
    result["no_digest_before_push"] = len(missed)
    result["earlier_generic_receipt"] = sum(link["any_message"]["timing"] == "before_push" for link in missed)
    result["matching_file_without_early_digest"] = sum(link["file_at_push"] == "match" for link in missed)
    return result


def text(report: Row) -> list[str]:
    data = report["notices"]
    lines = [f"Cross-seat prerequisites {data['links']}"]
    for trial in report["trials"]:
        for link in trial.get("notices", []):
            lines.append(f"{trial['trial']} #{link['producer_completion']} to claim #{link['dependent_claim']}   "
                         f"cited push {link['dependent_push'] or 'unknown'}   file {link['file_at_push']}   "
                         f"any message {link['any_message']['timing']}   digest {link['digest']['timing']}   "
                         f"revision and digest {link['revision_and_digest']['timing']}")
    lines.append(f"No digest received before a cited push for {data['no_digest_before_push']} links. "
                 f"Of these, {data['earlier_generic_receipt']} had an earlier message and "
                 f"{data['matching_file_without_early_digest']} had matching file bytes.")
    lines.append(LIMIT)
    return lines
