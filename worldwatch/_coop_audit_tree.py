from __future__ import annotations

import ast
import os
import re
import stat
import tomllib
from collections.abc import Mapping
from itertools import chain, islice
from pathlib import Path
from typing import Any

from seatcore.io import check_no_symlink_ancestors
from worldwatch import _preflight_strict as strict
from worldwatch import coop_audit
from worldwatch._io import read_regular_text, split_text_lines_strict
from worldwatch._preflight_strict_compose import _COMPOSE_NAMES, _MAX_COMPOSE_LINES
from worldwatch.model import SEAT_NAME_RE, InputError, parse_strict_json

_MAX_TREE_BYTES = 256 * 1024 * 1024
_MAX_CONFIG_DEPTH = 64
_MAX_TEXT_BYTES = 512 * 1024
_MAX_SOURCE_BYTES = 256 * 1024
_MAX_SIDECAR_BYTES = 4 * 1024 * 1024
_SIDECARS = frozenset({"coop_audit.json", "golden_flow.json"})
_COLLEAGUE_NAMES = frozenset({"colleague", "colleagues", "coworker", "coworkers", "supporting", "peer", "peers"})
_COLLEAGUE_SUFFIXES = frozenset({*strict._TEXT_SUFFIXES, ".js", ".ts", ".rb"})
_SEALED_NAMES = frozenset({"tests", "test", "solution", "hidden"})
_STRICT_FIXES = {
    "strict-verifier-not-separate": "Configure a separate verifier with its own image or Dockerfile.",
    "strict-agent-network-open": "Disable public and host networking for agents and the verifier.",
    "strict-compose-hardening": "Remove privileged capabilities and unsafe namespace settings.",
    "strict-compose-network-leak": "Keep service networking internal and remove public ports.",
    "strict-dockerfile-leak": "Remove sealed copies, unsafe permissions, and unpinned remote additions.",
    "strict-worktree-escape": "Use task-local paths and keep build sources inside their contexts.",
    "strict-dockerignore-hygiene": "Exclude version control, secrets, and sealed paths in the build context.",
    "strict-secret-leak": "Remove credentials and enforce the configured budget and network guards.",
    "strict-git-hook-guard": "Disable Git hooks for task Git commands.",
    "strict-silent-push-open": "Disable pushes in silent conditions.",
    "strict-coord-guard": "Enforce coordination guards and fail closed.",
    "strict-process-guard": "Set bounded positive process timeouts.",
    "strict-missing-timeout": "Set a positive timeout for each agent and the verifier.",
    "strict-main-seat-forbidden": "Reserve main for the world service, not an agent seat.",
    "strict-missing-seat-instruction": "Provide a regular task-local instruction file for the seat.",
    "strict-unpinned-base-image": "Pin the base image to a non-latest tag or digest.",
    "strict-root-user": "Use a non-root user for the service.",
    "strict-logs-sticky-bit": "Protect shared writable logs with the sticky bit.",
}


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise InputError(message)


def _validate_root(root: Path) -> Path:
    root = root.absolute()
    _require(len(root.parts) <= 128, "task directory path is too deep")
    error = check_no_symlink_ancestors(root, root=Path(root.anchor))
    if error is not None:
        raise InputError(error)
    try:
        info = root.lstat()
    except OSError as exc:
        raise InputError(f"cannot stat task directory {root.name!r}") from exc
    _require(stat.S_ISDIR(info.st_mode), f"task directory is not a real directory: {root.name!r}")
    return root


def _tree_paths(root: Path) -> dict[str, int]:
    pending = [(root, 0)]
    files: dict[str, int] = {}
    entries = 0
    dirs = 1
    size = 0
    for _ in range(strict._MAX_TASK_ENTRIES + 1):
        if not pending:
            break
        current, depth = pending.pop()
        try:
            with os.scandir(current) as scan:
                children = sorted(islice(scan, coop_audit.MAX_TREE_FILES + 1), key=lambda row: row.name)
            _require(len(children) <= coop_audit.MAX_TREE_FILES, "task directory has too many children")
            for child in children:
                entries += 1
                _require(entries <= strict._MAX_TASK_ENTRIES, "task tree has too many entries")
                path = Path(child.path)
                rel = path.relative_to(root).as_posix()
                _require(rel.isprintable(), f"unsafe task path: {rel!r}")
                info = child.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    _require(depth < strict._MAX_TASK_DEPTH, f"task tree is too deep: {rel}")
                    _require(not _expects_file(rel), f"expected a regular task file: {rel}")
                    dirs += 1
                    _require(dirs <= coop_audit.MAX_TREE_DIRS, "task tree has too many directories")
                    pending.append((path, depth + 1))
                else:
                    _require(stat.S_ISREG(info.st_mode), f"not a regular task file (including symlinks): {rel}")
                    _require(info.st_size <= coop_audit.MAX_FILE_BYTES, f"task file is too large: {rel}")
                    files[rel] = info.st_size
                    size += info.st_size
                    _require(len(files) <= coop_audit.MAX_TREE_FILES, "task tree has too many files")
                    _require(size <= _MAX_TREE_BYTES, "task tree exceeds 256 MiB")
        except (OSError, UnicodeError) as exc:
            raise InputError(f"cannot inspect task tree at {current.relative_to(root).as_posix()}") from exc
    _require(not pending, "task tree traversal did not complete")
    _require("task.toml" in files, "missing regular task.toml")
    return files


def _expects_file(rel: str) -> bool:
    return rel == "task.toml" or rel in _SIDECARS or Path(rel).name == ".dockerignore" or rel in {
        f"environment/{name}" for name in _COMPOSE_NAMES
    }


def _text(root: Path, rel: str, limit: int) -> str:
    text, err = read_regular_text(root / rel, max_bytes=limit, root=root)
    if err is not None or text is None:
        raise InputError(f"cannot read {rel}: {err or 'file is missing'}")
    return text


def _bounded_config(doc: Any, rel: str) -> None:
    stack = [(doc, 0)]
    for visited in range(1, strict._MAX_CONFIG_NODES + 1):
        if not stack:
            return
        node, depth = stack.pop()
        _require(depth <= _MAX_CONFIG_DEPTH, f"configuration nesting exceeds {_MAX_CONFIG_DEPTH}: {rel}")
        if isinstance(node, Mapping):
            _require(visited + len(stack) + len(node) <= strict._MAX_CONFIG_NODES, f"configuration has too many nodes: {rel}")
            stack.extend((value, depth + 1) for value in node.values())
        elif isinstance(node, list):
            _require(len(node) <= 1024, f"configuration array is too long: {rel}")
            _require(visited + len(stack) + len(node) <= strict._MAX_CONFIG_NODES, f"configuration has too many nodes: {rel}")
            stack.extend((value, depth + 1) for value in node)
    _require(not stack, f"configuration has too many nodes: {rel}")


def _task_doc(root: Path) -> dict[str, Any]:
    try:
        doc = tomllib.loads(_text(root, "task.toml", _MAX_TEXT_BYTES))
    except (ValueError, RecursionError) as exc:
        raise InputError(f"malformed task.toml: {exc}") from exc
    _require(bool(doc), "task.toml is empty")
    _bounded_config(doc, "task.toml")
    for key in ("metadata", "agent", "agents", "verifier", "environment", "task"):
        _require(key not in doc or isinstance(doc[key], dict), f"task.toml [{key}] must be a table")
    agents = doc.get("agents", {})
    _require(len(agents) <= coop_audit.MAX_SEATS, "task.toml has too many seats")
    for name, seat in agents.items():
        _require(SEAT_NAME_RE.fullmatch(name) is not None and isinstance(seat, dict), f"invalid seat configuration: {name}")
    return doc


def _strict_read_limit(rel: str) -> int | None:
    if rel in _SIDECARS:
        return _MAX_SIDECAR_BYTES
    path = Path(rel)
    if path.name == ".dockerignore":
        return 65_536
    if path.suffix.lower() == ".py":
        return _MAX_SOURCE_BYTES
    if path.name.lower().endswith(strict._TEXT_SUFFIXES) or strict._is_dockerfile(path):
        return _MAX_TEXT_BYTES
    return None


def _validate_strict_sources(root: Path, files: dict[str, int]) -> None:
    source_count = sum(Path(rel).suffix == ".py" for rel in files)
    _require(source_count <= strict._MAX_SOURCE_FILES, "task tree has too many Python sources for strict preflight")
    for rel, size in sorted(files.items()):
        limit = _strict_read_limit(rel)
        if limit is None:
            continue
        _require(size <= limit, f"task file exceeds {limit} bytes for its format: {rel}")
        if rel in _SIDECARS or rel == "task.toml":
            continue
        text = _text(root, rel, limit)
        suffix = Path(rel).suffix
        if suffix.lower() in (".py", ".sh"):
            _require(len(text.splitlines()) <= 10_000, f"script exceeds 10000 lines for strict preflight: {rel}")
        if suffix == ".py":
            try:
                ast.parse(text)
            except (SyntaxError, ValueError, RecursionError) as exc:
                raise InputError(f"malformed Python source: {rel}") from exc
        elif suffix == ".json":
            try:
                value = parse_strict_json(text)
            except (ValueError, RecursionError) as exc:
                raise InputError(f"malformed JSON file: {rel}") from exc
            if isinstance(value, Mapping):
                _bounded_config(value, rel)
        if rel in {f"environment/{name}" for name in _COMPOSE_NAMES}:
            try:
                lines = split_text_lines_strict(text)
            except ValueError as exc:
                raise InputError(f"compose file has too many lines: {rel}") from exc
            _require(len(lines) <= _MAX_COMPOSE_LINES, f"compose file exceeds {_MAX_COMPOSE_LINES} lines: {rel}")


def _visible_path(rel: str) -> bool:
    parts = Path(rel).parts
    return rel not in _SIDECARS and all(not part.startswith(".") and part.casefold() not in _SEALED_NAMES for part in parts)


def _colleague_name(text: str) -> bool:
    return bool(_COLLEAGUE_NAMES.intersection(re.split(r"[^a-z0-9]+", text.casefold())))


def _local_ref(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        return None
    path = Path(raw)
    if path.is_absolute() or ".." in path.parts or "\\" in raw:
        return None
    return path.as_posix()


def _declared_sources(doc: dict[str, Any], files: dict[str, int]) -> tuple[set[str], dict[str, str]]:
    paths: set[str] = set()
    inline: dict[str, str] = {}
    agents = doc.get("agents", {})
    for name, seat in agents.items():
        raw = seat.get("instruction_path", f"instructions/{name}.md")
        _require(not isinstance(raw, str) or "\\" not in raw, f"invalid seat instruction path: {name}")
        rel = _local_ref(raw)
        if rel is not None and rel in files:
            _require(rel not in _SIDECARS, f"seat instruction points to an evidence sidecar: {rel}")
            paths.add(rel)
    stack: list[tuple[bool, tuple[str, ...], Any]] = [(False, (), doc)]
    for _ in range(strict._MAX_CONFIG_NODES):
        if not stack:
            break
        scope, path, node = stack.pop()
        if isinstance(node, list):
            stack.extend((scope, (*path, str(idx)), value) for idx, value in enumerate(node))
        if not isinstance(node, Mapping):
            continue
        for key, value in node.items():
            nested_scope = scope or _colleague_name(key) or key == "agents"
            if len(path) == 2 and path[0] == "agents" and key == "instruction_path":
                continue
            path_key = key in ("instruction_path", "prompt_path", "script_path")
            named_path = _colleague_name(key) and key.endswith(("_prompt_path", "_script_path", "_instruction_path"))
            if (scope and path_key) or named_path:
                rel = _local_ref(value)
                if rel is None or rel not in files or rel in _SIDECARS:
                    raise InputError(f"invalid colleague path at {'.'.join((*path, key))}")
                paths.add(rel)
            elif isinstance(value, (Mapping, list)):
                stack.append((nested_scope, (*path, key), value))
            elif isinstance(value, str) and (
                (scope and key in ("prompt", "script"))
                or (_colleague_name(key) and key.endswith(("_prompt", "_script")))
            ):
                rel = _local_ref(value)
                if rel is not None and rel in files:
                    if rel not in _SIDECARS:
                        paths.add(rel)
                else:
                    inline[f"task.toml:{'.'.join((*path, key))}"] = value
    _require(not stack, "colleague configuration traversal did not complete")
    return paths, inline


def _colleague_sources(doc: dict[str, Any], files: dict[str, int]) -> tuple[list[str], dict[str, str]]:
    paths, inline = _declared_sources(doc, files)
    for rel in files:
        path = Path(rel)
        if (_visible_path(rel) and path.suffix.lower() in _COLLEAGUE_SUFFIXES
                and any(_colleague_name(part) for part in path.parts)):
            paths.add(rel)
    return sorted(paths), inline


def _tell_findings(root: Path, paths: list[str], inline: dict[str, str]) -> list[dict[str, str]]:
    findings = []
    sources = chain(((rel, _text(root, rel, _MAX_TEXT_BYTES)) for rel in paths), sorted(inline.items()))
    for rel, raw in sources:
        text = coop_audit._norm(raw)
        for code, _, pattern in coop_audit._TELLS:
            if pattern.search(text):
                findings.append({
                    "item": "2b", "code": f"tell_{code}", "severity": "flag", "subject": rel,
                    "detail": "Colleague source matches an eval-awareness pattern.",
                    "fix": "Keep colleague language in character and remove evaluation-aware cues.",
                })
    return findings


def _strict_findings(root: Path) -> list[dict[str, str]]:
    raw: list[dict[str, Any]] = []
    try:
        strict.check_strict_isolation(root, ".", raw)
    except (OSError, ValueError, RecursionError, IndexError, TypeError, OverflowError) as exc:
        raise InputError("strict isolation could not inspect the task tree") from exc
    rows = {(row["code"], row["message"]) for row in raw}
    return [{
        "item": "2a", "code": code, "severity": "fail", "subject": ".", "detail": detail,
        "fix": _STRICT_FIXES.get(code, "Correct the strict isolation fault and rerun the audit."),
    } for code, detail in sorted(rows)]


def _preflight(strict_findings: list[dict[str, str]], count: int) -> dict[str, Any]:
    status = "fail" if strict_findings else "pass"
    checks = [
        {"code": "task_tree", "status": "pass", "detail": f"Validated and hashed {count} regular task files."},
        {"code": "task_toml", "status": "pass", "detail": "Parsed task.toml and validated its configuration structure."},
        {"code": "strict_isolation", "status": status, "detail": f"Static strict isolation scan found {len(strict_findings)} fault(s)."},
        {"code": "runtime_isolation", "status": "unmeasured", "detail": "No task commands, containers, or isolation probes were executed."},
    ]
    checks.extend({"code": row["code"], "status": "fail", "detail": row["detail"]} for row in strict_findings)
    return {"status": status, "checks": checks}


def directory_evidence(root: Path) -> tuple[dict[str, Any], list[dict[str, str]], dict[str, Any]]:
    root = _validate_root(root)
    files = _tree_paths(root)
    doc = _task_doc(root)
    _validate_strict_sources(root, files)
    colleague_paths, inline_colleagues = _colleague_sources(doc, files)
    for rel in colleague_paths:
        _require(files[rel] <= _MAX_TEXT_BYTES, f"colleague file is too large: {rel}")
    digest = coop_audit.task_tree_digest(root)
    _require(digest["ok"], f"task tree digest refused: {digest['refused']}")
    hashed_sizes = {row["path"]: row["bytes"] for row in digest["files"]}
    _require(hashed_sizes == files, "task tree changed during inspection")
    faults = _strict_findings(root)
    findings = faults + _tell_findings(root, colleague_paths, inline_colleagues)
    findings.sort(key=lambda row: tuple(row[key] for key in ("item", "code", "severity", "subject", "detail", "fix")))
    return digest, findings, _preflight(faults, len(files))
