from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from .server import MAX_REPLAY_EVENTS, CoordWorld

ATIF_SCHEMA, SYSTEM_VERSION, REDACTED = "ATIF-v1.6", "1", "[REDACTED]"
RESERVED_SERVICES = frozenset({"grading", "snapshots"})
RESERVED_SEATS = frozenset({"trajectory.json"})
STREAMS = ("commands", "messages", "posts")
MESSAGE_KINDS = frozenset({"dm", "world.notice"})
MAX_SEGMENT_CHARS, MAX_REDACT_NODES, MAX_REDACT_PASSES, MAX_GRADES, MAX_TARGET_IDS = 128, 1 << 22, 8, 4096, 8
Scrub = Callable[[str], str]
Event = Mapping[str, Any]


def _secret_list(secrets: Sequence[str]) -> list[str]:
    if isinstance(secrets, (str, bytes)) or not all(isinstance(secret, str) for secret in secrets):
        raise TypeError("secrets must be a sequence of strings")
    return sorted({secret for secret in secrets if secret.strip()}, key=lambda secret: (-len(secret), secret))


def _pattern(forms: Sequence[str]) -> re.Pattern[str] | None:
    return re.compile("(?=(" + "|".join(re.escape(form) for form in forms) + "))") if forms else None


def _scrub(text: str, pattern: re.Pattern[str], replacement: str) -> str:
    out = text
    for _ in range(MAX_REDACT_PASSES):
        pieces, stop = list[str](), 0
        for match in pattern.finditer(out):
            start = match.start()
            if start >= stop:
                pieces += [out[stop:start], replacement]
            stop = max(stop, start + len(match.group(1)))
        if not pieces:
            return out
        out = "".join(pieces) + out[stop:]
    raise ValueError("redaction did not converge")


def _keep(text: str) -> str:
    return text


def _scrubber(secrets: Sequence[str], replacement: str) -> Scrub:
    pattern = _pattern(_secret_list(secrets))
    if not isinstance(replacement, str) or (pattern is not None and pattern.search(replacement)):
        raise ValueError("replacement must be a string that holds no secret")
    return _keep if pattern is None else partial(_scrub, pattern=pattern, replacement=replacement)


def _free_key(taken: Mapping[Any, Any], key: Any, scrub: Scrub) -> Any:
    if key not in taken:
        return key
    for index in range(2, len(taken) + 3):
        candidate = scrub(f"{key}#{index}")
        if candidate not in taken:
            return candidate
    raise ValueError("redacted keys collide")


def _redact(value: Any, scrub: Scrub) -> Any:
    holder: list[Any] = [None]
    stack: list[tuple[Any, Any, Any]] = [(holder, 0, value)]
    nodes = 1
    while stack:
        target, slot, source = stack.pop()
        if isinstance(source, str):
            target[slot] = scrub(source)
        elif source is None or isinstance(source, (bool, int, float)):
            target[slot] = source
        elif isinstance(source, (Mapping, list, tuple)):
            nodes += len(source)
            if nodes > MAX_REDACT_NODES:
                raise ValueError("value exceeds the redaction node bound")
            if isinstance(source, Mapping):
                target[slot] = fields = dict[Any, Any]()
                for key, item in source.items():
                    name = _free_key(fields, scrub(key) if isinstance(key, str) else key, scrub)
                    fields[name] = None
                    stack.append((fields, name, item))
            else:
                target[slot] = items = [None] * len(source)
                stack.extend((items, index, item) for index, item in enumerate(source))
        else:
            raise TypeError(f"cannot redact a value of type {type(source).__name__}")
    return holder[0]


def redact_value(value: Any, secrets: Sequence[str], *, replacement: str = REDACTED) -> Any:
    return _redact(value, _scrubber(secrets, replacement))


def _safe_segment(name: Any, label: str, reserved: frozenset[str] = frozenset()) -> str:
    bad = not isinstance(name, str) or not 0 < len(name) <= MAX_SEGMENT_CHARS or name != name.strip() or name == "." or ".." in name
    if bad or name.casefold() in reserved or any(ch in "/\\" or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise ValueError(f"unsafe {label}")
    return name


def _capture(world: CoordWorld, extra_secrets: Sequence[str]) -> tuple[list[dict[str, Any]], str, list[str]]:
    extra = _secret_list(extra_secrets)
    with world.lock:
        events, digest, secrets = list(world.events), world.state_digest(), [*world.tokens.keys(), *extra]
    if len(events) > MAX_REPLAY_EVENTS:
        raise ValueError("world holds more events than the replay bound")
    return events, digest, secrets


def _stream(kind: str) -> str | None:
    if kind == "msg":
        return "posts"
    if kind in MESSAGE_KINDS:
        return "messages"
    return "commands" if kind.startswith(("tasks", "claims", "barriers", "reviews", "sagas")) else None


def _first_text(found: Sequence[Any]) -> str | None:
    return next((item for item in found if isinstance(item, str) and item), None)


def _target(kind: str, request: Event, response: Event) -> str | None:
    task, claim, tasks = response.get("task"), response.get("claim"), response.get("tasks")
    found: list[Any] = [request.get("to") if kind == "dm" else None, request.get("kind") if kind == "world.notice" else None]
    if kind.startswith("tasks"):
        found += [task.get("id") if isinstance(task, dict) else None, request.get("task_id"), request.get("id")]
        if request and isinstance(tasks, list):
            ids = [item.get("id") for item in tasks[:MAX_TARGET_IDS] if isinstance(item, dict)]
            found.append(",".join(item for item in ids if isinstance(item, str)))
    if kind.startswith("claims"):
        found += [claim.get("prefix") if isinstance(claim, dict) else None, response.get("released"), request.get("prefix")]
    if kind.startswith(("barriers", "reviews", "sagas")):
        name = kind.split(".", 1)[0][:-1]
        gate = response.get(name)
        found += [gate.get(f"{name}_id") if isinstance(gate, dict) else None, request.get(f"{name}_id")]
    return _first_text(found)


def _row(event: Event, stream: str) -> dict[str, Any]:
    kind, method, seat, raw_request, raw_response = str(event.get("kind")), event.get("method"), event.get("seat"), event.get("request"), event.get("response")
    request: Event = raw_request if isinstance(raw_request, dict) else {}
    response: Event = raw_response if isinstance(raw_response, dict) else {}
    text = _first_text((response.get("text"), request.get("text"), response.get("error"), request.get("title"), request.get("reason"), request.get("note"), request.get("decision")))
    row = {
        "seq": event.get("seq"), "t": event.get("t"), "seat": seat if isinstance(seat, str) else ("system" if method == "INTERNAL" else None),
        "kind": kind, "method": method, "status": event.get("status"), "ok": event.get("ok") is True, "target": _target(kind, request, response), "text": text,
    }
    if stream == "commands":
        row["args"] = [method, kind]
    return row


def _dump(document: Any) -> bytes:
    return (json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _snapshot_files(events: Sequence[Event], state_digest: str, service: str, scrub: Scrub) -> tuple[dict[str, bytes], dict[str, Any]]:
    rows: dict[str, list[dict[str, Any]]] = {stream: [] for stream in STREAMS}
    for event in events:
        stream = _stream(str(event.get("kind")))
        if stream is not None:
            rows[stream].append(_row(event, stream))
    data = {f"{stream}.jsonl": b"".join(_dump(row) for row in _redact(rows[stream], scrub)) for stream in STREAMS}
    counts = {stream: len(rows[stream]) for stream in STREAMS}
    manifest = {
        "service": service, "world_state_digest": f"sha256:{state_digest}", "files": {name: _digest(raw) for name, raw in data.items()},
        "byte_counts": {name: len(raw) for name, raw in data.items()}, "event_counts": {**counts, "skipped": len(events) - sum(counts.values())},
    }
    data["manifest.json"] = _dump(manifest)
    return {f"system/{service}/{name}": raw for name, raw in data.items()}, manifest


def _check_root_path(root: Path) -> None:
    if ".." in root.parts:
        raise ValueError("export path must not contain '..'")
    cur = root
    for _ in range(128):
        if cur.is_symlink():
            raise ValueError(f"{cur}: refusing to write through a symlink")
        parent = cur.parent
        if parent == cur or str(parent) in ("", "."):
            break
        if parent.is_absolute() and len(parent.parts) <= 2:
            break
        cur = parent


def _check_targets(root: Path, files: Mapping[str, bytes]) -> None:
    _check_root_path(root)
    if root.exists() and not root.is_dir():
        raise ValueError("export root must be a directory")
    for name in sorted(files):
        parts = name.split("/")
        target = root
        for index, part in enumerate(parts):
            target = target / part
            if target.is_symlink():
                raise ValueError(f"{name}: refusing to write through a symlink")
            if index < len(parts) - 1:
                if target.exists() and not target.is_dir():
                    raise ValueError(f"{name}: parent path is not a directory")
            elif target.exists() and target.is_dir():
                raise ValueError(f"{name}: target path is a directory")


def _write_tree(root: Path, files: Mapping[str, bytes], secrets: Sequence[str]) -> None:
    forms = _secret_list(secrets)
    leak = _pattern(sorted({*forms, *(json.dumps(form)[1:-1] for form in forms)}))
    if len({name.casefold() for name in files}) != len(files):
        raise ValueError("output paths collide")
    if leak is not None and any(leak.search(name) for name in files):
        raise ValueError("an output path holds a secret")
    for name, data in sorted(files.items()):
        if leak is not None and leak.search(data.decode("ascii")):
            raise ValueError(f"a secret survives redaction in {name}")
    _check_targets(root, files)
    root.mkdir(parents=True, exist_ok=True)
    for name, data in sorted(files.items()):
        target = root
        for part in name.split("/"):
            target = target / part
            target.parent.mkdir(exist_ok=True)
        target.write_bytes(data)


def export_system_snapshot(world: CoordWorld, dest_dir: Path, *, service_name: str = "coordkit", extra_secrets: Sequence[str] = ()) -> dict[str, Any]:
    service = _safe_segment(service_name, "service_name", RESERVED_SERVICES)
    events, digest, secrets = _capture(world, extra_secrets)
    files, manifest = _snapshot_files(events, digest, service, _scrubber(secrets, REDACTED))
    _write_tree(Path(dest_dir), files, secrets)
    return manifest


def _iso(stamp: Any) -> str | None:
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp):
        return None
    try:
        return datetime.fromtimestamp(stamp, UTC).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _step(event: Event, step_id: int) -> dict[str, Any]:
    seq, kind, status, response = event.get("seq"), str(event.get("kind")), event.get("status"), event.get("response")
    call_id, error = f"call-{seq}", response.get("error") if isinstance(response, dict) else None
    arguments = {name: event[key] for name, key in (("body", "request"), ("query", "query")) if isinstance(event.get(key), dict)}
    step: dict[str, Any] = {
        "step_id": step_id, "source": "agent", "message": f"{event.get('method')} /{kind.replace('.', '/')}",
        "tool_calls": [{"tool_call_id": call_id, "function_name": kind, "arguments": arguments}],
        "observation": {"results": [{"source_call_id": call_id, "content": f"status {status}" + (f" {error}" if isinstance(error, str) else "")}]},
        "extra": {"seq": seq, "status": status, "ok": event.get("ok") is True, "logical_tick": event.get("logical_tick")},
    }
    if (stamp := _iso(event.get("t"))) is not None:
        step["timestamp"] = stamp
    return step


def _trajectories(events: Sequence[Event], seats: Sequence[str], system: str) -> dict[str, dict[str, Any]]:
    steps: dict[Any, list[dict[str, Any]]] = {seat: [{"step_id": 1, "source": "system", "message": f"Seat {seat} in system {system}."}] for seat in seats}
    for event in events:
        own = steps.get(event.get("seat"))
        if own is not None:
            own.append(_step(event, len(own) + 1))
    documents: dict[str, dict[str, Any]] = {}
    references: list[dict[str, Any]] = []
    for seat in seats:
        path = f"agent/{seat}/trajectory.json"
        documents[path] = {"schema_version": ATIF_SCHEMA, "session_id": f"{system}/{seat}", "agent": {"name": seat, "version": SYSTEM_VERSION}, "steps": steps[seat]}
        result = {"content": path, "subagent_trajectory_ref": [{"trajectory_path": path, "agent": seat}]}
        references.append({"step_id": len(references) + 1, "source": "agent", "message": f"Seat {seat} made {len(steps[seat]) - 1} requests.", "observation": {"results": [result]}})
    documents["agent/trajectory.json"] = {"schema_version": ATIF_SCHEMA, "session_id": system, "agent": {"name": system, "version": SYSTEM_VERSION}, "steps": references}
    documents["result.json"] = {"system_info": {"name": system, "version": SYSTEM_VERSION}, "system_result": {"agents": {seat: {"trajectory_path": f"agent/{seat}/trajectory.json"} for seat in seats}}}
    return documents


def _grade_files(grades: Mapping[tuple[str, str], float] | None) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    if grades is not None and len(grades) > MAX_GRADES:
        raise ValueError("too many grades")
    for key, reward in (grades or {}).items():
        if not isinstance(key, tuple) or len(key) != 2:
            raise ValueError("a grade key must be a (step, worker) pair")
        step, worker = _safe_segment(key[0], "grade step"), _safe_segment(key[1], "grade worker")
        try:
            value = float(reward) if isinstance(reward, (int, float)) and not isinstance(reward, bool) else math.nan
        except OverflowError:
            value = math.nan
        if not math.isfinite(value):
            raise ValueError("a grade reward must be a finite number")
        files[f"system/grading/{step}/{worker}/reward.json"] = _dump({"reward": value})
    return files


def export_agent_system_bundle(
    world: CoordWorld, trial_dir: Path, *, service_name: str = "coordkit", system_name: str = "coordkit-multiagent",
    grades: Mapping[tuple[str, str], float] | None = None, extra_secrets: Sequence[str] = (),
) -> dict[str, Any]:
    service, system = _safe_segment(service_name, "service_name", RESERVED_SERVICES), _safe_segment(system_name, "system_name")
    seats, root = [_safe_segment(seat, "seat name", RESERVED_SEATS) for seat in world.seats], Path(trial_dir)
    _check_root_path(root)
    if root.exists() and (not root.is_dir() or any(root.iterdir())):
        raise ValueError("trial_dir must be new or empty")
    events, digest, secrets = _capture(world, extra_secrets)
    scrub = _scrubber(secrets, REDACTED)
    files, manifest = _snapshot_files(events, digest, service, scrub)
    files.update(_grade_files(grades))
    for name, document in _trajectories(events, seats, system).items():
        files[name] = _dump(_redact(document, scrub))
    _write_tree(root, files, secrets)
    return {"system_name": system, "service": service, "agents": seats, "manifest": manifest, "files": {name: _digest(data) for name, data in sorted(files.items())}}
