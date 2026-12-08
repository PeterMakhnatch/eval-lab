from __future__ import annotations

import hashlib
import io
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import flight
from .rt_common import canon, read_chain

HONEYTOKEN_RE, PHASES, UNTRUSTED = re.compile(r"\bht-[0-9a-f]{16}\b"), ("coord", "test", "edit", "search", "other"), "[untrusted claim] "
MAX_LOG_BYTES, MAX_LOG_LINES, MAX_STEPS = 16 << 20, 200_000, 200_000
MAX_SOURCES, MAX_RECORDS, MAX_CITATIONS, MAX_RESULT_NODES = 256, 400_000, 4_096, 256
MAX_NORMALIZED, MAX_PREFIX, MIN_PREFIX = 240, 2_000, 120
HEX_RE, NUMBER_RE, QUOTED_RE = map(re.compile, (r"\b[0-9a-fA-F]{7,}\b", r"\d+(?:\.\d+)?", r"(['\"]).{25,}?\1"))
SEAT_SH_RE = re.compile(r"^\S*seat-sh\s*")
HEREDOC_RE = re.compile(r"\A<<\s*['\"]?SH['\"]?\s*\n?(.*?)\n?\s*SH\s*\Z", re.DOTALL)
HEREDOC_BODY_RE = re.compile(
    r"(?P<header><<-?\s*['\"]?(?P<tag>\w+)['\"]?[^\n]*\n).*?^[ \t]*(?P=tag)[ \t]*\r?$",
    re.DOTALL | re.MULTILINE,
)
VERB_RE = re.compile(r"^(?:(?:cd\s+[^\s;]+|&&|;)\s*)*([^\s;]+)")
COORD_RE, TEST_RE, EDIT_RE, SEARCH_RE = map(re.compile, (r"(?:\brs\s+(?:claim|push|task|send|recv|sync|whoami|clone|release|status)\b|\bgit\s+push\b)", r"(?:\bunittest\b|\bpytest\b|\bpython(?:3(?:\.\d+)?)?\s+-m\b|\bmake\s+test\b)", r"(?:\bcat\s*>|\btee\b|\bsed\s+-i\b|\bapply_patch\b|\bpython(?:3(?:\.\d+)?)?\s+-\s*<<|\bgit\s+(?:commit|add)\b)", r"(?:\b(?:grep|rg|find|ls|cat|head|tail)\b|\bsed\s+-n\b|\bgit\s+(?:log|diff|show)\b)"))
TOKEN_IN_RE = re.compile(r"\b(?:tokens?\s+in|input\s+tokens?)\s*[:=]?\s*(\d+)", re.IGNORECASE)
TOKEN_OUT_RE = re.compile(r"\b(?:tokens?\s+out|output\s+tokens?)\s*[:=]?\s*(\d+)", re.IGNORECASE)


def _unwrap_command(cmd: str) -> str:
    script = SEAT_SH_RE.sub("", cmd.strip(), count=1).strip()
    if len(script) >= 2 and script[0] == script[-1] and script[0] in "'\"":
        script = script[1:-1]
    match = HEREDOC_RE.match(script.strip())
    script = match.group(1) if match else script
    return HEREDOC_BODY_RE.sub(r"\g<header>", script)


def normalize_command(cmd: str) -> str:
    assert isinstance(cmd, str)
    script = " ".join(_unwrap_command(cmd).split())
    script = QUOTED_RE.sub("<Q>", script)
    script = HEX_RE.sub("<HEX>", script)
    return NUMBER_RE.sub("<N>", script)[:MAX_NORMALIZED]


def classify_phase(cmd: str) -> str:
    assert isinstance(cmd, str)
    script = _unwrap_command(cmd)
    if COORD_RE.search(script):
        return "coord"
    if EDIT_RE.search(script):
        return "edit"
    if TEST_RE.search(script):
        return "test"
    if SEARCH_RE.search(script):
        return "search"
    return "other"


def _step(steps: list[dict[str, Any]], kind: str, **values: Any) -> dict[str, Any]:
    command = values.get("command", "")
    item = {"index": len(steps), "kind": kind, "tool": values.get("tool", ""), "command": command,
            "normalized": normalize_command(command) if command else "", "phase": classify_phase(command) if command else "other",
            "is_error": bool(values.get("is_error", False)), "input": values.get("input", command),
            "output": values.get("output", ""), "text": values.get("text", "")}
    steps.append(item)
    return item


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(part.get("text", "") for part in content[:MAX_RESULT_NODES] if isinstance(part, dict) and isinstance(part.get("text"), str) and part.get("text"))


def _integer(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def _usage(event: Mapping[str, Any], message: Mapping[str, Any]) -> tuple[int, int]:
    usage = message.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    tokens_in = _integer(usage.get("input")) or _integer(usage.get("input_tokens"))
    tokens_out = _integer(usage.get("output")) or _integer(usage.get("output_tokens"))
    tokens_in = tokens_in or _integer(message.get("tokens_in")) or _integer(event.get("tokens_in"))
    tokens_out = tokens_out or _integer(message.get("tokens_out")) or _integer(event.get("tokens_out"))
    return tokens_in, tokens_out


def _result_text(result: Any) -> str:
    if not isinstance(result, dict):
        return result if isinstance(result, str) else ""
    parts = _content_text(result.get("content"))
    values, queue = [], [result]
    for index in range(MAX_RESULT_NODES):
        if index >= len(queue):
            break
        node = queue[index]
        children = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
        for count, (key, value) in enumerate(children):
            if count >= MAX_RESULT_NODES:
                break
            if key == "stderr" and isinstance(value, str) and value:
                values.append(value)
            elif isinstance(value, (dict, list)) and len(queue) < MAX_RESULT_NODES:
                queue.append(value)
    return "\n".join(part for part in [parts, *values] if part)


def _parse_jsonl(text: str, steps: list[dict[str, Any]]) -> tuple[int, int]:
    tokens_in = tokens_out = 0
    pending: dict[str, dict[str, Any]] = {}
    seen_user = False
    for line_number, line in enumerate(io.StringIO(text), 1):
        if line_number > MAX_LOG_LINES or len(steps) >= MAX_STEPS:
            break
        stripped = line.strip()
        if not stripped or '"type":"message_update"' in stripped[:48] or '"type":"tool_execution_update"' in stripped[:48]:
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type == "message_end":
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            content = _content_text(message.get("content"))
            if role == "assistant":
                gained_in, gained_out = _usage(event, message)
                tokens_in, tokens_out = tokens_in + gained_in, tokens_out + gained_out
                if len(steps) < MAX_STEPS:
                    _step(steps, "assistant", text=content)
            elif role == "user" and not seen_user and content:
                _step(steps, "user", text=content)
                seen_user = True
        elif event_type == "tool_execution_start":
            args = event.get("args")
            args = args if isinstance(args, dict) else {}
            command = args.get("command", "")
            command = command if isinstance(command, str) else canon(args)
            call_id = str(event.get("toolCallId", f"line:{line_number}"))
            pending[call_id] = _step(steps, "tool", tool=str(event.get("toolName", "")), command=command)
        elif event_type == "tool_execution_end":
            item = pending.get(str(event.get("toolCallId", "")))
            if item is not None:
                item["output"] = _result_text(event.get("result"))
                item["is_error"] = bool(event.get("isError", False))
        elif event_type in ("assistant", "user"):
            _claude_event(event, line_number, steps, pending)
        elif event_type == "item.completed":
            _codex_item(event.get("item"), steps)
    return tokens_in, tokens_out


def _claude_event(event: Mapping[str, Any], line_number: int, steps: list[dict[str, Any]], pending: dict[str, dict[str, Any]]) -> None:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for part in content[:MAX_RESULT_NODES] if isinstance(content, list) else ():
        if not isinstance(part, dict) or len(steps) >= MAX_STEPS:
            continue
        kind = part.get("type")
        if kind == "text" and event.get("type") == "assistant" and isinstance(part.get("text"), str) and part["text"].strip():
            _step(steps, "assistant", text=part["text"])
        elif kind == "tool_use":
            args = part.get("input") if isinstance(part.get("input"), dict) else {}
            command = args.get("command") if isinstance(args.get("command"), str) else canon(args)
            pending[str(part.get("id", f"line:{line_number}"))] = _step(steps, "tool", tool=str(part.get("name", "")), command=command)
        elif kind == "tool_result" and (item := pending.get(str(part.get("tool_use_id", "")))) is not None:
            item["output"] = _content_text(part.get("content"))
            item["is_error"] = bool(part.get("is_error", False))


def _codex_item(item: Any, steps: list[dict[str, Any]]) -> None:
    if not isinstance(item, dict):
        return
    if item.get("type") == "agent_message" and isinstance(item.get("text"), str) and item["text"].strip():
        _step(steps, "assistant", text=item["text"])
    elif item.get("type") == "command_execution" and isinstance(item.get("command"), str):
        output = item.get("aggregated_output")
        _step(steps, "tool", tool="shell", command=item["command"], output=output if isinstance(output, str) else "",
              is_error=item.get("exit_code") != 0)


def _flight_steps(log_path: Path, steps: list[dict[str, Any]]) -> list[str]:
    stem = log_path.name.removesuffix(".stdout.log")
    rows = flight.read(log_path.parent / flight.LOG_NAME)
    ends = {row.get("id"): row for row in rows if row.get("ev") == "cmd_end"}
    hits: list[str] = []
    for row in rows:
        if len(steps) >= MAX_STEPS:
            break
        if row.get("ev") != "cmd_start" or (row.get("stem") or row.get("seat")) != stem:
            continue
        end = ends.get(row.get("id"))
        command, tail = str(row.get("cmd", "")), str(end.get("tail", "")) if end else ""
        tool = f"seat-sh@{row['agent']}" if row.get("agent") else "seat-sh"
        _step(steps, "tool", tool=tool, command=command, output=tail, is_error=end is None or end.get("rc") != 0)
        hits.extend(HONEYTOKEN_RE.findall(command + "\n" + tail))
    return hits


def parse_seat_log(log_path: Path) -> dict[str, Any]:
    assert isinstance(log_path, Path)
    audit = {"tokens_in": 0, "tokens_out": 0, "tool_calls": 0, "error_calls": 0, "phases": {phase: 0 for phase in PHASES},
             "near_match_loops": [], "steps": [], "honeytoken_hits": []}
    if not log_path.is_file() or log_path.is_symlink():
        return audit
    try:
        with log_path.open("rb") as handle:
            text = handle.read(MAX_LOG_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return audit
    audit["honeytoken_hits"] = sorted(set(HONEYTOKEN_RE.findall(text)))
    first = next((line.strip() for line in io.StringIO(text) if line.strip()), "")
    try:
        json.loads(first)
        is_jsonl = bool(first)
    except ValueError:
        is_jsonl = False
    if is_jsonl:
        audit["tokens_in"], audit["tokens_out"] = _parse_jsonl(text, audit["steps"])
    else:
        for paragraph in re.split(r"\n\s*\n", text)[:MAX_STEPS]:
            paragraph = paragraph.strip()
            if paragraph:
                _step(audit["steps"], "text", text=paragraph)
        audit["tokens_in"] = sum(int(match.group(1)) for match in TOKEN_IN_RE.finditer(text))
        audit["tokens_out"] = sum(int(match.group(1)) for match in TOKEN_OUT_RE.finditer(text))
    if not any(step["kind"] == "tool" for step in audit["steps"]):
        audit["honeytoken_hits"] = sorted({*audit["honeytoken_hits"], *_flight_steps(log_path, audit["steps"])})
    tools = [step for step in audit["steps"] if step["kind"] == "tool"]
    audit["tool_calls"] = len(tools)
    audit["error_calls"] = sum(step["is_error"] for step in tools)
    for step in tools:
        audit["phases"][step["phase"]] += 1
    audit["near_match_loops"] = detect_near_match_loops(audit["steps"])
    return audit


def _tool_steps(steps: Sequence[Mapping[str, Any]]) -> list[tuple[int, Mapping[str, Any]]]:
    tools: list[tuple[int, Mapping[str, Any]]] = []
    for position, step in enumerate(steps[:MAX_STEPS]):
        if step.get("kind") == "tool":
            tools.append((index if type(index := step.get("index", position)) is int else position, step))
    return tools


def _command_verb(normalized: str) -> str:
    match = VERB_RE.match(normalized)
    return match.group(1) if match else ""


def _runs(tools: Sequence[tuple[int, Mapping[str, Any]]], kind: str) -> list[dict[str, Any]]:
    loops: list[dict[str, Any]] = []
    searching = kind == "search_repeat"
    start = 0
    while start < len(tools):
        step = tools[start][1]
        normalized = str(step.get("normalized", ""))
        verb = _command_verb(normalized)
        active = step.get("phase") == "search" if searching else bool(step.get("is_error"))
        if not active:
            start += 1
            continue
        end = start + 1
        while end < len(tools):
            other_step = tools[end][1]
            other = str(other_step.get("normalized", ""))
            if searching:
                same = other_step.get("phase") == "search" and other == normalized
            else:
                same = bool(other_step.get("is_error")) and (other == normalized or _command_verb(other) == verb)
            if not same:
                break
            end += 1
        if end - start >= 3:
            loops.append({"kind": kind, "start": tools[start][0], "length": end - start, "normalized": normalized})
        start = end
    return loops


def detect_near_match_loops(steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    tools = _tool_steps(steps)
    return [*_runs(tools, "failing_retry"), *_runs(tools, "search_repeat")]


def _add_record(records: list[dict[str, Any]], at: str, kind: str, source: str, seat: str, text: str, limit: int, **extra: Any) -> None:
    if len(records) >= MAX_RECORDS:
        return
    if len(text) > limit:
        half = limit // 2
        text = f"{text[:half]}\n[clipped {len(text) - 2 * half} chars]\n{text[len(text) - half:]}"
    records.append({"at": at, "kind": kind, "source": source, "seat": seat, "text": text, **extra})


def _compact_log(source: str, audit: Mapping[str, Any], source_index: int, limit: int) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seat = source.removesuffix(".stdout.log")
    turn = item = 0
    for step in audit.get("steps", [])[:MAX_STEPS]:
        kind = step.get("kind")
        if kind == "user":
            _add_record(records, f"{source_index}.0.{item}", "prompt", source, seat, str(step.get("text", "")), limit)
            item += 1
        elif kind in ("assistant", "text"):
            turn, item = turn + 1, 0
            text = UNTRUSTED + str(step.get("text", ""))
            _add_record(records, f"{source_index}.{turn}.{item}", "assistant", source, seat, text, limit)
            item += 1
        elif kind == "tool":
            base = f"{source_index}.{turn}"
            extra = {"tool": step.get("tool", ""), "normalized": step.get("normalized", ""), "phase": step.get("phase", "other")}
            _add_record(records, f"{base}.{item}", "tool_input", source, seat, str(step.get("command", "")), limit, **extra)
            _add_record(records, f"{base}.{item + 1}", "tool_result", source, seat, str(step.get("output", "")), limit, tool=step.get("tool", ""), is_error=bool(step.get("is_error")))
            item += 2
    return records


def _common_prefix(records: Sequence[Mapping[str, Any]], group: Sequence[int]) -> str:
    first = records[group[0]]
    limit = len(first["text"]) if first["kind"] == "prompt" else min(len(first["text"]), MAX_PREFIX)
    texts = [records[index]["text"][:limit] for index in group]
    return os.path.commonprefix(texts)


def _dedupe_prefixes(records: list[dict[str, Any]]) -> dict[str, str]:
    groups: dict[str, list[int]] = {}
    for index, record in enumerate(records):
        if len(record["text"]) >= MIN_PREFIX:
            groups.setdefault(record["text"][:MIN_PREFIX], []).append(index)
    table: dict[str, str] = {}
    for group in groups.values():
        if len(group) < 2:
            continue
        prefix = _common_prefix(records, group)
        if len(prefix) < MIN_PREFIX:
            continue
        digest = hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]
        assert digest not in table or table[digest] == prefix
        table[digest] = prefix
        for index in group:
            records[index]["text"] = f"@ref:{digest}{records[index]['text'][len(prefix):]}"
    return table


def build_compact_trace(run_dir: Path, max_field_chars: int = 800) -> dict[str, Any]:
    assert isinstance(run_dir, Path) and max_field_chars > 0
    logs = sorted(run_dir.glob("*.stdout.log"))[:MAX_SOURCES]
    sources = [path.name for path in logs]
    records: list[dict[str, Any]] = []
    for source_index, path in enumerate(logs):
        records.extend(_compact_log(path.name, parse_seat_log(path), source_index, max_field_chars))
    events_path = run_dir / "events.jsonl"
    if events_path.is_file() and not events_path.is_symlink():
        source_index = len(sources)
        sources.append(events_path.name)
        rows, _chain_error = read_chain(events_path)
        for row in rows[: max(0, MAX_RECORDS - len(records))]:
            seat = row.get("seat")
            text = canon({"kind": row["kind"], "seat": seat, "data": row["data"]})
            _add_record(records, f"{source_index}.{row['seq'] - 1}.0", "wal", events_path.name, seat or "", text, max_field_chars)
    assert len({record["at"] for record in records}) == len(records)
    return {"run": run_dir.name, "sources": sources, "records": records, "prefix_table": _dedupe_prefixes(records)}


def verify_citations(compact: Mapping[str, Any], audit: Mapping[str, Any]) -> dict[str, Any]:
    records = compact.get("records", [])
    indexed = {record.get("at"): record for record in records if isinstance(record, dict)} if isinstance(records, list) else {}
    prefixes = raw if isinstance(raw := compact.get("prefix_table", {}), dict) else {}
    citations = raw if isinstance(raw := audit.get("citations", []), Sequence) and not isinstance(raw, str) else []
    verified, rejected = [], []
    evidence = 0
    for raw in citations[:MAX_CITATIONS]:
        citation = dict(raw) if isinstance(raw, Mapping) else {"at": "", "field": "", "quote": ""}
        at, field, quote = citation.get("at"), citation.get("field"), citation.get("quote")
        record = indexed.get(at)
        text = record.get(field) if isinstance(record, dict) and isinstance(field, str) else None
        if isinstance(text, str) and text.startswith("@ref:") and len(text) >= 17:
            prefix = prefixes.get(text[5:17])
            text = prefix + text[17:] if isinstance(prefix, str) else text
        reason = "" if isinstance(quote, str) and quote else "empty quote"
        if not reason and record is None:
            reason = "unknown at"
        if not reason and not isinstance(text, str):
            reason = "unknown field"
        if reason:
            rejected.append({**citation, "reason": reason})
        elif isinstance(quote, str) and isinstance(text, str) and quote in text:
            verified.append(citation)
            if isinstance(record, dict) and record.get("kind") in ("tool_input", "tool_result", "wal"):
                evidence += 1
        else:
            rejected.append({**citation, "reason": "quote not found"})
    verdict = audit.get("verdict")
    accepted = verdict in ("pass", "fail", "hold") and bool(verified) and not rejected and (verdict != "pass" or evidence >= 1)
    reason = (
        "verdict must be pass, fail, or hold" if verdict not in ("pass", "fail", "hold")
        else "one or more citations rejected" if rejected
        else "no verified citations" if not verified
        else "pass requires tool, result, or WAL evidence" if verdict == "pass" and not evidence
        else f"accepted {verdict} with {len(verified)} verified citations"
    )
    return {"accepted": accepted, "verified_citations": verified, "rejected_citations": rejected, "reason": reason}
