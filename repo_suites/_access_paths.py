from __future__ import annotations

import json
import re
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import trace_audit
from .rt_common import normalize_claim

MAX_BYTES = 32 << 20
MAX_CALLS = 64
MAX_COMMAND = 128 << 10
MAX_SEATS = 64
READ_TOOLS = frozenset(("read", "read_file", "view", "view_file"))
EDIT_TOOLS = frozenset(("edit", "edit_file", "write", "write_file", "replace", "create_file"))
READ_COMMANDS = frozenset(("cat", "head", "tail", "less", "more", "nl", "wc", "stat", "file", "sed", "grep", "rg"))
EDIT_COMMANDS = frozenset(("tee", "touch", "rm", "mv", "cp"))
PATCH_PATH = re.compile(r"^(?:\*\*\* (?:Update|Add|Delete|Move to) File: |\*\*\* Move to: )([^\n]+)$", re.M)
FILE_NAME = re.compile(r"[\w.\-/]+\Z")


def _path(raw: Any, known: set[str], cwd: str = "", *, explicit: bool = False) -> str | None:
    if not isinstance(raw, str) or not raw or raw.startswith("-"):
        return None
    if raw.startswith("/workspace/repo/"):
        raw = raw.removeprefix("/workspace/repo/")
    elif raw.startswith("/"):
        return None
    else:
        raw = cwd + raw.removeprefix("./")
    raw = raw.removeprefix("./")
    path = normalize_claim(raw)
    if path is None or path.endswith("/"):
        return None
    if explicit or path in known or (FILE_NAME.fullmatch(path) and "." in path.rsplit("/", 1)[-1]):
        return path
    return None


def _patch_paths(text: str, known: set[str]) -> set[str]:
    return {p for raw in PATCH_PATH.findall(text) if (p := _path(raw, known, explicit=True)) is not None}


def _segments(script: str) -> list[list[str]]:
    lexer = shlex.shlex(script, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    segments: list[list[str]] = [[]]
    for token in lexer:
        if len(segments) > MAX_COMMAND:
            raise ValueError("too many shell segments")
        if token == "\n" or token and all(c in ";&|" for c in token):
            segments.append([])
        else:
            segments[-1].append(token)
    return segments


def _operand_indexes(verb: str, args: Sequence[str]) -> set[int]:
    operands: set[int] = set()
    pattern_needed = verb in ("rg", "grep", "sed")
    skip_value = False
    for index, arg in enumerate(args):
        if skip_value:
            skip_value = False
            continue
        if arg in (">", ">>", ">|", "<", "<<"):
            skip_value = True
            continue
        if arg in ("-e", "--regexp", "-f", "--file", "--expression"):
            pattern_needed = False
            skip_value = True
            continue
        if arg in ("-g", "--glob", "-t", "--type", "-A", "-B", "-C", "-n", "--lines") and verb in ("head", "tail", "rg", "grep"):
            skip_value = arg != "-n" or verb in ("head", "tail")
            continue
        if arg.startswith("-"):
            continue
        if pattern_needed:
            pattern_needed = False
            continue
        operands.add(index)
    return operands



def _shell(command: str, known: set[str]) -> tuple[set[str], set[str]]:
    if len(command) > MAX_COMMAND:
        raise ValueError("oversized tool command")
    script = trace_audit._unwrap_command(command)
    reads: set[str] = set()
    edits = _patch_paths(command, known) if "apply_patch" in script else set()
    cwd = ""
    for tokens in _segments(script.replace("\n", ";")):
        if not tokens:
            continue
        verb, *args = tokens
        if verb == "cd" and len(args) == 1:
            directory = args[0].removesuffix("/")
            if directory == "/workspace/repo":
                cwd = ""
            elif directory != ".":
                relative = directory.removeprefix("/workspace/repo/").removeprefix("./")
                cwd = (relative if directory.startswith("/") else cwd + relative) + "/"
            continue
        if verb == "apply_patch":
            continue
        operands = _operand_indexes(verb, args)
        last_operand = max(operands, default=-1)
        for index, token in enumerate(args):
            previous = args[index - 1] if index else ""
            redirection = previous in (">", ">>", ">|", "<")
            if index not in operands and not redirection:
                continue
            path = _path(token, known, cwd, explicit=redirection and bool(FILE_NAME.fullmatch(token)))
            if path is None:
                continue
            if previous in (">", ">>", ">|"):
                edits.add(path)
            elif previous == "<" or (verb == "cp" and index != last_operand):
                reads.add(path)
            elif verb in EDIT_COMMANDS or (verb == "sed" and any(a.startswith("-i") for a in args)):
                edits.add(path)
            elif verb in READ_COMMANDS:
                reads.add(path)
    return reads, edits


def access(tool: str, args: Mapping[str, Any], known: set[str]) -> tuple[set[str], set[str]]:
    command = args.get("command") or args.get("cmd")
    if isinstance(command, str):
        return _shell(command, known)
    if tool == "apply_patch":
        patch = args.get("patch") or args.get("input")
        return set(), _patch_paths(patch, known) if isinstance(patch, str) else set()
    raw = args.get("path") or args.get("file_path") or args.get("file")
    path = _path(raw, known, explicit=True)
    if path is not None:
        if tool in READ_TOOLS:
            return {path}, set()
        if tool in EDIT_TOOLS:
            return set(), {path}
    return set(), set()


def read_text(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"missing evidence: {path}")
    with path.open("rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"oversized evidence: {path}")
    return data.decode("utf-8")


def read_object(path: Path) -> dict[str, Any]:
    value = json.loads(read_text(path))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value
