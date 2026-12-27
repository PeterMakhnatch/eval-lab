from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

_MAX_HEADER = 200_000
_MAX_PATHS = 12
_WRAPPER = re.compile(r"""(?:(?:/usr)?/bin/)?(?:bash|sh|zsh|dash) -(?:lc|c) (["'])""")
_CLAUSE = re.compile(r"[^;&|]+")
_PATH = re.compile(r"/[\w./-]+\.patch")
Command = tuple[int, str, bytes]


def _commands(messages: list[dict[str, str]]) -> Iterator[Command]:
    for index, message in enumerate(messages):
        text = message["content"]
        if message["role"] == "assistant" and text.startswith("[command] "):
            header, _, body = text.partition("\n")
            yield index, header.removeprefix("[command] ") if len(header) <= _MAX_HEADER else "", body.encode()


def _clauses(header: str) -> Iterator[str]:
    shell = _WRAPPER.match(header)
    if shell:
        header = header[shell.end():].removesuffix(shell[1])
    for match in _CLAUSE.finditer(header):
        clause = match[0].strip(" \t")
        if clause.count("'") % 2 or clause.count('"') % 2:
            return
        if any(c in clause for c in ("`", "\\", "$", "\r", "\x00")):
            return
        if clause and "'" not in clause and '"' not in clause:
            yield clause


def _diff(clause: str) -> bool:
    return clause == "git diff" or clause.startswith("git diff ")


def _paths(header: str, action: str) -> Iterator[str]:
    count = 0
    for clause in _clauses(header):
        if action == "write":
            command, sep, path = clause.partition(" > ")
            if not sep or not _diff(command) or ">" in command or "<" in command:
                continue
        elif clause.startswith(action + " "):
            path = clause[len(action) + 1:]
        else:
            continue
        if len(path) > 4096 or "/shared/" not in path or not _PATH.fullmatch(path):
            continue
        if any(part in ("", ".", "..") for part in path[1:].split("/")):
            continue
        yield path
        count += 1
        if count == _MAX_PATHS:
            return


def witness(left: list[dict[str, str]], right: list[dict[str, str]],
            lead: bytes, member: bytes) -> dict[str, Any]:
    assert len(left) <= 4096 and len(right) <= 4096 and lead and member
    writes: dict[str, int] = {}
    for i, header, body in _commands(right):
        if member in body:
            for path in _paths(header, "write"):
                writes.setdefault(path, i)
    first = next((i for i, m in enumerate(left) if member in m["content"].encode()), None)
    commands = list(_commands(left))
    first_output = None
    read = False
    candidates = []
    final = -1
    for i, header, body in commands:
        if lead in body and any(_diff(clause) for clause in _clauses(header)):
            final = i
        if first_output is None and member in body:
            first_output = i
        if not body.startswith(member) or body[len(member):len(member) + 1] not in (b"", b"\n"):
            continue
        for path in _paths(header, "cat"):
            if path in writes:
                read = True
                if first == i:
                    candidates.append(path)
    assert len(candidates) <= _MAX_PATHS
    if first is not None and candidates:
        uses: dict[str, int] = {}
        for i, header, _ in commands:
            if first < i < final:
                for path in _paths(header, "git apply"):
                    uses[path] = i
        for path in candidates:
            if path in uses:
                assert first_output == first < uses[path] < final
                return dict(label="sequence", indices=[writes[path], first, uses[path], final], first_output=first)
    label = "read" if read else "bytes" if first_output is not None else "no_match"
    return dict(label=label, indices=None, first_output=first_output)
