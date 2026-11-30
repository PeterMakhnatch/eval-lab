from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from worldwatch._io import read_regular_text, split_text_lines_strict
from worldwatch._preflight_rules import inspect_compose_topology, make_finding, strip_yaml_comment

_COMPOSE_NAMES = ("docker-compose.yaml", "docker-compose.yml", "compose.yaml", "compose.yml")
_MAX_COMPOSE_LINES = 50_000
_HOST_NAMESPACE_KEYS = frozenset({"pid", "ipc", "uts", "userns_mode", "cgroup"})
_PUSH_KEYS = frozenset({"allow_push", "push_enabled", "git_push"})
_MODE_KEYS = frozenset({"comms_mode", "channel_mode", "mode"})


@dataclass(frozen=True, slots=True)
class _Entry:
    path: tuple[str, ...]
    key: str
    value: str
    sequence: bool
    text: str


def _scalar(raw: str) -> str:
    value = raw.strip().strip(",")
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
        inner = value[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\") if value[0] == '\"' else inner.replace("''", "'")
    return value


def _key_value(text: str) -> tuple[str, str]:
    key, sep, value = text.strip().partition(":")
    return (_scalar(key), value.strip()) if sep else ("", text.strip())


def _entries(lines: list[str]) -> list[_Entry]:
    result: list[_Entry] = []
    stack: list[tuple[int, str]] = []
    for raw in lines[:_MAX_COMPOSE_LINES]:
        clean = strip_yaml_comment(raw)
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip())
        stripped = clean.strip()
        sequence = stripped == "-" or stripped.startswith("- ")
        body = stripped[1:].strip() if sequence else stripped
        key, value = _key_value(body)
        if sequence:
            while stack and stack[-1][0] > indent:
                stack.pop()
        else:
            while stack and stack[-1][0] >= indent:
                stack.pop()
            if key:
                stack.append((indent, key))
        path = tuple(item[1] for item in stack)
        result.append(_Entry(path, key, value, sequence, stripped))
    return result


def _flow_pairs(raw: str) -> list[tuple[str, str]]:
    text = raw.strip()
    if not (text.startswith("{") and text.endswith("}")):
        return []
    inner = text[1:-1]
    parts: list[str] = []
    start = 0
    quote = ""
    for idx, char in enumerate(inner):
        if char in ("\"", "'") and (idx == 0 or inner[idx - 1] != "\\"):
            quote = "" if quote == char else (quote if quote else char)
        elif char == "," and not quote:
            parts.append(inner[start:idx])
            start = idx + 1
    parts.append(inner[start:])
    return [_key_value(part) for part in parts[:256] if _key_value(part)[0]]


def _service(entry: _Entry) -> str:
    return entry.path[1] if len(entry.path) >= 2 and entry.path[0] == "services" else ""


def _is_seat(service: str) -> bool:
    return bool(service and service not in ("main", "world"))


def _truthy(value: str) -> bool:
    return _scalar(value).lower() in ("true", "yes", "1", "on")


def _path_escapes(value: str) -> bool:
    clean = _scalar(value).replace("\\", "/")
    windows_absolute = len(clean) >= 2 and clean[0].isalpha() and clean[1] == ":"
    source = clean if clean.startswith("/") or windows_absolute else clean.split(":", 1)[0]
    return source.startswith("/") or windows_absolute or ".." in [part for part in source.split("/") if part]


def _check_entry(entry: _Entry, label: str, findings: list[dict[str, Any]]) -> None:
    key = entry.key.lower()
    value = _scalar(entry.value)
    low = value.lower()
    service = _service(entry)
    if key in ("cap_add", "devices"):
        findings.append(make_finding("strict-compose-hardening", f"compose forbids {entry.key}: {entry.text[:100]}", label))
    if key == "security_opt" and "unconfined" in entry.text.lower():
        findings.append(make_finding("strict-compose-hardening", "unconfined security option is forbidden", label))
    if key in _HOST_NAMESPACE_KEYS and low == "host":
        findings.append(make_finding("strict-compose-hardening", f"host namespace is forbidden: {entry.key}", label))
    if key == "restart" and low in ("always", "unless-stopped"):
        findings.append(make_finding("strict-compose-hardening", f"persistent restart policy is forbidden: {value}", label))
    if key == "privileged" and _truthy(value):
        findings.append(make_finding("strict-compose-hardening", "privileged services are forbidden", label))
    if key == "ports" and _is_seat(service):
        findings.append(make_finding("strict-compose-network-leak", f"seat service {service} publishes ports", label))
    if key == "network_mode" and low in ("bridge", "host"):
        findings.append(make_finding("strict-compose-network-leak", f"open compose network_mode: {value}", label))
    if "host-gateway" in entry.text.lower() or "host.docker.internal" in entry.text.lower():
        findings.append(make_finding("strict-compose-network-leak", "host gateway access is forbidden", label))
    if key in ("build", "context", "dockerfile", "source") and _path_escapes(value):
        findings.append(make_finding("strict-worktree-escape", f"compose path escapes its context: {value[:100]}", label))
    if entry.path and entry.path[-1] in ("volumes", "mounts", "binds") and _path_escapes(value):
        findings.append(make_finding("strict-worktree-escape", f"compose mount escapes its context: {value[:100]}", label))


def _environment(entries: list[_Entry]) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for entry in entries:
        service = _service(entry)
        if not service:
            continue
        env = result.setdefault(service, {})
        if entry.key == "environment":
            for key, value in _flow_pairs(entry.value):
                env[key.upper()] = _scalar(value)
        elif "environment" in entry.path and entry.key:
            env[entry.key.upper()] = _scalar(entry.value)
        elif "environment" in entry.path and entry.sequence and "=" in entry.value:
            key, value = entry.value.split("=", 1)
            env[key.strip().upper()] = _scalar(value)
    return result


def _check_environment(env: dict[str, dict[str, str]], label: str, findings: list[dict[str, Any]]) -> None:
    hub = env.get("main", env.get("world", {}))
    hub_raw = hub.get("SEAT_TOKENS")
    hub_tokens: dict[str, Any] = {}
    if hub_raw:
        try:
            parsed = json.loads(hub_raw)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict) and all(isinstance(key, str) for key in parsed):
            hub_tokens = parsed
        else:
            findings.append(make_finding("strict-coord-guard", "hub SEAT_TOKENS must be a JSON object", label))
    seats = {name: values for name, values in env.items() if _is_seat(name)}
    for service, values in sorted(seats.items()):
        for key, value in values.items():
            if (key == "SEAT_TOKENS" or key.startswith("HMAC")) and value and not value.startswith("$"):
                findings.append(make_finding("strict-secret-leak", f"hardcoded {key} on seat service {service}", label))
        mode = next((values[key.upper()].lower() for key in _MODE_KEYS if key.upper() in values), "")
        silent = mode == "silent" or _truthy(values.get("SILENT", "false"))
        if silent and any(_truthy(values.get(key.upper(), "false")) for key in _PUSH_KEYS):
            findings.append(make_finding("strict-silent-push-open", f"silent seat {service} can push", label))
        token = values.get("SEAT_TOKEN")
        if hub_raw and (not token or token not in hub_tokens):
            findings.append(make_finding("strict-coord-guard", f"seat {service} SEAT_TOKEN is absent from hub SEAT_TOKENS", label))
    if not hub_raw and any("SEAT_TOKEN" in values for values in seats.values()):
        findings.append(make_finding("strict-coord-guard", "seat SEAT_TOKEN values require hub SEAT_TOKENS", label))


def _check_compose(path: Path, task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    text, err = read_regular_text(path, max_bytes=2 * 1024 * 1024, root=task_dir)
    if err is not None or text is None:
        return
    try:
        lines = split_text_lines_strict(text)
    except ValueError:
        return
    inspect_compose_topology(lines, label, [])
    entries = _entries(lines)
    for entry in entries:
        _check_entry(entry, label, findings)
    _check_environment(_environment(entries), label, findings)


def check_strict_compose(task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    env_dir = task_dir / "environment"
    for name in _COMPOSE_NAMES:
        path = env_dir / name
        if os.path.lexists(path):
            _check_compose(path, task_dir, label, findings)
