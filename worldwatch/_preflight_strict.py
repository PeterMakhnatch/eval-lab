from __future__ import annotations

import ast
import contextlib
import fnmatch
import json
import os
import re
import shlex
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from worldwatch._io import read_regular_text, split_text_lines_strict, stat_regular_file
from worldwatch._preflight_rules import make_finding
from worldwatch._preflight_strict_compose import (
    _COMPOSE_NAMES,
    _entries,
    _scalar,
    check_strict_compose,
)
from worldwatch.model import as_map, finite_float

_MAX_TASK_ENTRIES = 5_000
_MAX_TASK_DEPTH = 12
_MAX_SOURCE_FILES = 128
_MAX_CONFIG_NODES = 10_000
_MAX_TIMEOUT_SEC = 86_400.0
_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(?:sk-or-v1-[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[A-Z0-9]{16})(?![A-Za-z0-9])")
_GIT_SUBPROC_RE = re.compile(r"\bsubprocess\.(?:run|Popen|call|check_output|check_call)\s*\([^\n]*[\"']git[\"']")
_SECRET_SUFFIXES = (".key", ".pem")
_TEXT_SUFFIXES = (".py", ".sh", ".toml", ".json", ".yaml", ".yml", ".txt", ".md", ".ini", ".cfg", ".conf")
_DOCKERIGNORE_SAMPLES = (".git/config", ".env", "id.pem", "id.key", "tests/verify.py", "solution/solve.sh", "hidden/answer")
_MODE_KEYS = frozenset({"comms_mode", "channel_mode", "mode"})
_PUSH_KEYS = frozenset({"allow_push", "push_enabled", "git_push"})


def _task_files(task_dir: Path) -> list[tuple[Path, str]]:
    result: list[tuple[Path, str]] = []
    stack: list[tuple[Path, int]] = [(task_dir, 0)]
    visited = 0
    while stack and visited < _MAX_TASK_ENTRIES:
        current, depth = stack.pop()
        if depth > _MAX_TASK_DEPTH:
            continue
        try:
            entries = sorted(os.scandir(current), key=lambda item: item.name, reverse=True)
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if visited > _MAX_TASK_ENTRIES:
                break
            path = Path(entry.path)
            rel = path.relative_to(task_dir).as_posix()
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append((path, depth + 1))
            elif entry.is_file(follow_symlinks=False):
                result.append((path, rel))
    result.sort(key=lambda item: item[1])
    return result


def _read(path: Path, task_dir: Path, max_bytes: int = 512 * 1024) -> str | None:
    text, err = read_regular_text(path, max_bytes=max_bytes, root=task_dir)
    return text if err is None else None


def _load_toml(task_dir: Path) -> Mapping[str, Any] | None:
    text = _read(task_dir / "task.toml", task_dir)
    if text is None:
        return None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None


def _config_nodes(doc: Mapping[str, Any]) -> Iterator[tuple[tuple[str, ...], Any]]:
    stack: list[tuple[tuple[str, ...], Any]] = [((), doc)]
    visited = 0
    while stack and visited < _MAX_CONFIG_NODES:
        path, node = stack.pop()
        visited += 1
        yield path, node
        if isinstance(node, Mapping):
            for key, value in node.items():
                stack.append(((*path, str(key)), value))
        elif isinstance(node, list):
            for idx, value in enumerate(node[:1024]):
                stack.append(((*path, str(idx)), value))


def _regular(path: Path, task_dir: Path) -> bool:
    info, err = stat_regular_file(path, root=task_dir)
    return err is None and info is not None


def _verifier_dockerfile(verifier: Mapping[str, Any], task_dir: Path) -> bool:
    raw = verifier.get("dockerfile")
    if isinstance(raw, str) and raw.strip():
        candidate = Path(raw)
        if not candidate.is_absolute() and ".." not in candidate.parts:
            return _regular(task_dir / candidate, task_dir)
        return False
    return any(_regular(path, task_dir) for path in (task_dir / "tests" / "Dockerfile", task_dir / "environment" / "verifier" / "Dockerfile"))


def _check_verifier(doc: Mapping[str, Any], task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    verifier = as_map(doc.get("verifier"))
    separate = verifier.get("environment_mode") == "separate"
    image = verifier.get("image")
    has_image = isinstance(image, str) and bool(image.strip())
    if not separate or not (has_image or _verifier_dockerfile(verifier, task_dir)):
        findings.append(make_finding("strict-verifier-not-separate", "strict isolation requires a separate verifier with a Dockerfile or image", label))


def _check_agent_network(doc: Mapping[str, Any], label: str, findings: list[dict[str, Any]]) -> None:
    agent = as_map(doc.get("agent"))
    environment = as_map(doc.get("environment"))
    agents = as_map(doc.get("agents"))
    if agent:
        mode = agent.get("network_mode", environment.get("network_mode"))
        if mode != "no-network" or agent.get("allow_internet") is True:
            findings.append(make_finding("strict-agent-network-open", "[agent] must use network_mode = \"no-network\"", label))
    for name, raw in sorted(agents.items()):
        seat = as_map(raw)
        mode = seat.get("network_mode", agent.get("network_mode", environment.get("network_mode")))
        if mode != "no-network" or seat.get("allow_internet") is True:
            findings.append(make_finding("strict-agent-network-open", f"agent {name} must use no-network isolation", label))
    verifier = as_map(doc.get("verifier"))
    if verifier.get("network_mode") in ("public", "host") or verifier.get("allow_internet") is True:
        findings.append(make_finding("strict-agent-network-open", "verifier public/host networking and Internet access are forbidden", label))


def _check_process(doc: Mapping[str, Any], label: str, findings: list[dict[str, Any]]) -> None:
    direct_paths = {("agent", "timeout_sec"), ("verifier", "timeout_sec")}
    for section in ("agent", "verifier"):
        value = finite_float(as_map(doc.get(section)).get("timeout_sec"))
        if value is None or value <= 0.0:
            findings.append(make_finding("strict-missing-timeout", f"[{section}].timeout_sec must be numeric and greater than zero", label))
        elif value > _MAX_TIMEOUT_SEC:
            findings.append(make_finding("strict-process-guard", f"[{section}].timeout_sec must not exceed 86400", label))
    for path, node in _config_nodes(doc):
        if path in direct_paths:
            continue
        if path and path[-1].endswith("timeout_sec"):
            value = finite_float(node)
            if value is None or not 0.0 < value <= _MAX_TIMEOUT_SEC:
                findings.append(make_finding("strict-process-guard", f"{'.'.join(path)} must be in (0, 86400]", label))


def _check_agents(doc: Mapping[str, Any], task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    agents = as_map(doc.get("agents"))
    for name, raw in sorted(agents.items()):
        if name == "main":
            findings.append(make_finding("strict-main-seat-forbidden", "[agents.main] is forbidden; main is the world service", label))
        seat = as_map(raw)
        raw_path = seat.get("instruction_path", f"instructions/{name}.md")
        valid = isinstance(raw_path, str) and bool(raw_path.strip()) and "\0" not in raw_path
        candidate = Path(raw_path) if valid else Path()
        if valid:
            valid = not candidate.is_absolute() and ".." not in candidate.parts
        if valid and not _regular(task_dir / candidate, task_dir):
            valid = False
        if not valid:
            findings.append(make_finding("strict-missing-seat-instruction", f"agent {name} needs a regular task-local instruction file", label))


def _string_list(value: Any) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return None


def _check_config(doc: Mapping[str, Any], label: str, findings: list[dict[str, Any]]) -> None:
    for path, node in _config_nodes(doc):
        key = path[-1] if path else ""
        if key == "budget_enforced" and node is False:
            findings.append(make_finding("strict-secret-leak", "budget_enforced must remain true", label))
        if key == "allow_unenforced_network" and node is True:
            findings.append(make_finding("strict-secret-leak", "allow_unenforced_network must remain false", label))
        if key == "model_upstream" and node == "subscription":
            findings.append(make_finding("strict-secret-leak", "subscription model upstream is forbidden", label))
        if not isinstance(node, Mapping):
            continue
        silent = node.get("silent") is True or any(str(node.get(key, "")).lower() == "silent" for key in _MODE_KEYS)
        if silent and any(node.get(key) is True for key in _PUSH_KEYS):
            findings.append(make_finding("strict-silent-push-open", "silent execution cannot enable pushes", label))
        if silent and any(node.get(key) is True for key in ("channel", "direct_messages", "notices_enabled", "inbox_enabled")):
            findings.append(make_finding("strict-coord-guard", "silent execution contradicts enabled communication channels", label))
        if node.get("channel") is False and node.get("requires_channel") is True:
            findings.append(make_finding("strict-coord-guard", "channel-disabled task cannot require channel coordination", label))
        plugins = _string_list(node.get("plugins"))
        order = _string_list(node.get("plugin_load_order"))
        if plugins is not None and (order is None or plugins != order or len(set(order)) != len(order)):
            findings.append(make_finding("strict-coord-guard", "plugin load order must exactly match configured plugins", label))


def _docker_instructions(text: str) -> list[str]:
    result: list[str] = []
    pending = ""
    for raw in text.splitlines()[:10_000]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        pending = f"{pending} {stripped}".strip()
        if pending.endswith("\\"):
            pending = pending[:-1].rstrip()
            continue
        result.append(pending)
        pending = ""
    if pending:
        result.append(pending)
    return result


def _instruction_tokens(instruction: str) -> list[str]:
    operation, _, raw = instruction.partition(" ")
    body = raw.strip()
    if body.startswith("["):
        try:
            value = json.loads(body)
        except json.JSONDecodeError:
            value = None
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return [operation, *value]
    try:
        return shlex.split(instruction)
    except ValueError:
        return instruction.split()


def _is_dockerfile(path: Path) -> bool:
    name = path.name.lower()
    return name.startswith("dockerfile") or name.endswith(".dockerfile")


def _forbidden_docker_source(source: str) -> bool:
    clean = source.replace("\\", "/").strip("\"'")
    parts = [part for part in clean.split("/") if part and part != "."]
    return any(part in ("tests", "solution", "hidden", ".git", "keys") or part.startswith(".env") for part in parts)


def _base_image_pinned(image: str, stages: set[str]) -> bool:
    lowered = image.lower()
    if lowered == "scratch" or lowered in stages:
        return True
    if "@" in image:
        return re.fullmatch(r"[^@]+@[A-Za-z][A-Za-z0-9_+.-]*:[A-Za-z0-9=_-]+", image) is not None
    final = image.rsplit("/", 1)[-1]
    _, separator, tag = final.rpartition(":")
    return bool(separator and tag and tag.lower() != "latest")


def _chmod_calls(command: str) -> Iterator[tuple[str, list[str]]]:
    for match in re.finditer(r"\bchmod\b[^;&|\n]*", command):
        try:
            args = shlex.split(match.group(0), comments=True)[1:]
        except ValueError:
            args = match.group(0).split()[1:]
        while args and args[0].startswith("-") and args[0] != "--":
            args = args[1:]
        if args and args[0] == "--":
            args = args[1:]
        if len(args) >= 2:
            yield args[0], [target for target in args[1:] if target != "--"]


def _numeric_chmod_mode(mode: str) -> bool:
    return re.fullmatch(r"0?[0-7]{3,4}", mode) is not None


def _legacy_chmod_mode(mode: str) -> bool:
    return re.search(r"(?:777|[2467][0-7]{3})\b", mode) is not None


def _mode_effects(mode: str) -> tuple[bool, bool]:
    if _numeric_chmod_mode(mode):
        bits = int(mode, 8)
        return bool(bits & 0o022), bool(bits & 0o1000)
    writable = sticky = False
    for clause in mode.split(","):
        match = re.fullmatch(r"([ugoa]*)([-+=])([rwxXst]*)", clause)
        if match is None:
            return False, False
        who, operation, permissions = match.groups()
        who = who or "a"
        if operation in ("+", "=") and "w" in permissions and any(item in who for item in "goa"):
            writable = True
        if operation in ("+", "=") and "t" in permissions:
            sticky = True
    return writable, sticky


def _log_path(target: str) -> str | None:
    path = Path(target.strip("'\""))
    clean = str(path)
    if ".." not in path.parts and (clean == "/logs" or clean.startswith("/logs/")):
        return clean
    return None


def _logs_sticky_violation(commands: list[str]) -> bool:
    candidates: list[tuple[int, str]] = []
    stickies: dict[str, int] = {}
    for index, command in enumerate(commands):
        for mode, targets in _chmod_calls(command):
            if _numeric_chmod_mode(mode) and int(mode, 8) & 0o6000:
                continue
            writable, sticky = _mode_effects(mode)
            for target in targets:
                log = _log_path(target)
                if log is not None and sticky:
                    stickies[log] = max(index, stickies.get(log, -1))
                elif log is not None and writable and not _legacy_chmod_mode(mode):
                    candidates.append((index, log))
    return any(stickies.get(target, -1) < index for index, target in candidates)


def _forbidden_chmod(instruction: str) -> bool:
    for mode, targets in _chmod_calls(instruction):
        if re.search(r"[ug]\+s", mode):
            return True
        if not _legacy_chmod_mode(mode):
            continue
        _, sticky = _mode_effects(mode)
        allowed = sticky and bool(targets) and all(_log_path(target) is not None for target in targets)
        if not allowed:
            return True
    return False


def _is_root_user(value: str) -> bool:
    return value.split(":", 1)[0] in ("root", "0")


def _check_dockerfile(path: Path, rel: str, task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    text = _read(path, task_dir)
    if text is None:
        return
    stages: set[str] = set()
    stage_users: dict[str, bool] = {}
    current_stage: str | None = None
    root_user = False
    run_commands: list[str] = []
    for instruction in _docker_instructions(text):
        tokens = _instruction_tokens(instruction)
        if not tokens:
            continue
        operation = tokens[0].upper()
        args = [token for token in tokens[1:] if not token.startswith("--")]
        if operation == "FROM":
            root_user = stage_users.get(args[0].lower(), False) if args else False
            current_stage = None
            if not args or not _base_image_pinned(args[0], stages):
                findings.append(make_finding("strict-unpinned-base-image", f"{rel} FROM must use a non-latest tag, digest, scratch, or earlier stage", label))
            if len(args) >= 3 and args[1].upper() == "AS":
                stage = args[2].lower()
                current_stage = stage
                stages.add(stage)
                stage_users[stage] = root_user
        elif operation == "USER":
            root_user = bool(args) and _is_root_user(args[0])
            if current_stage is not None:
                stage_users[current_stage] = root_user
        sources = args[:-1] if operation in ("COPY", "ADD") and len(args) >= 2 else []
        if any(_forbidden_docker_source(source) for source in sources):
            findings.append(make_finding("strict-dockerfile-leak", f"{rel} copies sealed or secret material", label))
        if operation == "ADD" and any(source.startswith(("http://", "https://")) for source in sources):
            pinned = any(token.lower().startswith("--checksum=sha256:") for token in tokens[1:]) or any("checksum=sha256:" in source.lower() for source in sources)
            if not pinned:
                findings.append(make_finding("strict-dockerfile-leak", f"{rel} has an unpinned remote ADD", label))
        if operation == "RUN":
            run_commands.append(instruction)
            if _forbidden_chmod(instruction) or "nopasswd" in instruction.lower():
                findings.append(make_finding("strict-dockerfile-leak", f"{rel} enables setuid, world writes, or passwordless sudo", label))
        from_stage = any(token.startswith("--from=") for token in tokens[1:])
        escapes = any(".." in Path(source).parts or source.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", source) for source in sources)
        if operation in ("COPY", "ADD") and escapes and not from_stage:
            findings.append(make_finding("strict-worktree-escape", f"{rel} source escapes the build context", label))
    if _logs_sticky_violation(run_commands):
        findings.append(make_finding("strict-logs-sticky-bit", f"{rel} grants group/other writes to /logs without the sticky bit", label))
    if root_user:
        findings.append(make_finding("strict-root-user", f"{rel} final effective USER is root", label))


def _compose_commands(entries: list[Any]) -> list[str]:
    grouped: dict[tuple[str, ...], list[str]] = {}
    for entry in entries:
        base = entry.path[:3]
        if not entry.sequence and len(entry.path) == 3 and entry.path[0] == "services" and entry.key.lower() in ("command", "entrypoint"):
            value = _scalar(entry.value)
            parsed = None
            if value.startswith("["):
                try:
                    parsed = _string_list(json.loads(value))
                except json.JSONDecodeError:
                    try:
                        parsed = _string_list(ast.literal_eval(value))
                    except (SyntaxError, ValueError):
                        parsed = None
            grouped[entry.path] = parsed if parsed is not None else ([value] if value else [])
        elif entry.sequence and len(entry.path) == 3 and base in grouped:
            grouped[base].append(_scalar(entry.value))
    return [" ".join(values) for values in grouped.values() if values]


def _check_root_compose(task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    for name in _COMPOSE_NAMES:
        path = task_dir / "environment" / name
        if not os.path.lexists(path):
            continue
        text = _read(path, task_dir, max_bytes=2 * 1024 * 1024)
        if text is None:
            continue
        try:
            lines = split_text_lines_strict(text)
        except ValueError:
            continue
        entries = _entries(lines)
        if any(_logs_sticky_violation([command]) for command in _compose_commands(entries)):
            findings.append(make_finding("strict-logs-sticky-bit", f"environment/{name} grants group/other writes to /logs without the sticky bit", label))
        flagged: set[str] = set()
        for entry in entries:
            if entry.sequence or len(entry.path) != 3 or entry.path[0] != "services" or entry.key.lower() != "user":
                continue
            service = entry.path[1]
            if service not in flagged and _is_root_user(_scalar(entry.value)):
                flagged.add(service)
                findings.append(make_finding("strict-root-user", f"environment/{name} service {service} runs as root", label))


def _ignore_match(rule: str, sample: str) -> bool:
    clean = rule.strip().replace("\\", "/").removeprefix("./").removeprefix("/").rstrip("/")
    if not clean:
        return False
    parts = sample.split("/")
    if "/" not in clean:
        return any(fnmatch.fnmatchcase(part, clean) for part in parts)
    variants = (sample, *("/".join(parts[idx:]) for idx in range(1, len(parts))))
    variants += tuple("/".join(parts[:idx]) for idx in range(1, len(parts)))
    patterns = (clean, clean.removeprefix("**/"))
    return any(fnmatch.fnmatchcase(value, pattern) or fnmatch.fnmatchcase(value, f"{pattern}/*") for value in variants for pattern in patterns)


def _dockerignore_complete(text: str) -> bool:
    for sample in _DOCKERIGNORE_SAMPLES:
        ignored = False
        for raw in text.splitlines()[:2_000]:
            rule = raw.strip()
            if not rule or rule.startswith("#"):
                continue
            negated = rule.startswith("!")
            if _ignore_match(rule[1:] if negated else rule, sample):
                ignored = not negated
        if not ignored:
            return False
    return True


def _check_dockerignores(files: list[tuple[Path, str]], task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    available = {rel: path for path, rel in files if path.name == ".dockerignore"}
    parents = sorted({str(Path(rel).parent) for path, rel in files if _is_dockerfile(path)})
    for parent in parents:
        rel = ".dockerignore" if parent == "." else f"{parent}/.dockerignore"
        text = _read(available[rel], task_dir, 65_536) if rel in available else None
        if text is None or not _dockerignore_complete(text):
            findings.append(make_finding("strict-dockerignore-hygiene", f"{rel} must exclude VCS, secret, and sealed paths", label))


def _check_secret_files(files: list[tuple[Path, str]], task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    for path, rel in files:
        name = path.name.lower()
        if (name.startswith(".env") and not name.endswith((".example", ".template"))) or name.endswith(_SECRET_SUFFIXES):
            findings.append(make_finding("strict-secret-leak", f"secret-bearing file is forbidden: {rel}", label))
            continue
        if not (name.endswith(_TEXT_SUFFIXES) or _is_dockerfile(path)):
            continue
        text = _read(path, task_dir)
        if text is not None and _TOKEN_RE.search(text):
            findings.append(make_finding("strict-secret-leak", f"real credential token pattern in {rel}", label))


def _sh_git_unguarded(line: str) -> bool:
    for seg in re.split(r"[;&|]+", line):
        try:
            tokens = shlex.split(seg, comments=True)
        except ValueError:
            tokens = seg.split()
        idx = 0
        while idx < len(tokens) and (tokens[idx] in ("env", "command") or (idx > 0 and tokens[idx].startswith("-")) or "=" in tokens[idx]):
            idx += 1
        if idx < len(tokens) and Path(tokens[idx]).name == "git":
            args = tokens[idx + 1 :]
            hooks = [a.split("=", 1)[1] for i, a in enumerate(args) if a.startswith("-ccore.hooksPath=") or (a.startswith("core.hooksPath=") and i > 0 and args[i - 1] == "-c")]
            if not hooks or any(val != "/dev/null" for val in hooks):
                return True
    return False


def _check_git_hooks(files: list[tuple[Path, str]], task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    for path, rel in files:
        suffix = path.suffix.lower()
        text = _read(path, task_dir) if suffix in (".py", ".sh") else None
        if not text:
            continue
        lines = text.splitlines()[:10_000]
        if suffix == ".py":
            unsafe = any(_GIT_SUBPROC_RE.search(raw) and (not (vals := re.findall(r"core\.hooksPath=([^\s\"',\]\)]+)", raw)) or any(v != "/dev/null" for v in vals)) for raw in lines)
        else:
            unsafe = any(_sh_git_unguarded(raw) for raw in lines)
        if unsafe:
            findings.append(make_finding("strict-git-hook-guard", f"git execution lacks a disabled hook path in {rel}", label))


def _claim_guarded(text: str) -> bool:
    traversal = "\"..\"" in text or "'..'" in text
    absolute = ".is_absolute()" in text or re.search(r"startswith\s*\(\s*[\"']/", text) is not None
    colon = ".drive" in text or re.search(r"[\"']:[\"']\s+(?:not\s+)?in\s+", text) is not None
    return traversal and absolute and colon


def _plugin_ast_guard(tree: ast.Module) -> bool:
    values: dict[str, Any] = {}
    calls: list[tuple[int, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id.lower() in ("plugins", "plugin_load_order") and node.value is not None:
                    with contextlib.suppress(ValueError, TypeError):
                        values[target.id.lower()] = ast.literal_eval(node.value)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            func = node.value.func
            name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
            if "plugin" in name.lower():
                calls.append((node.lineno, name.lower()))
    plugins, order = values.get("plugins"), values.get("plugin_load_order")
    if isinstance(plugins, list) and (not isinstance(order, list) or plugins != order):
        return False
    loads = [line for line, name in calls if any(word in name for word in ("load", "import", "register"))]
    uses = [line for line, name in calls if any(word in name for word in ("get", "use", "activate", "resolve"))]
    return not loads or not uses or min(loads) < min(uses)


def _coordination_sources(files: list[tuple[Path, str]], task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    sources: list[str] = []
    unread_configured = False
    for path, rel in files:
        if path.suffix == ".json" and not unread_configured:
            text = _read(path, task_dir)
            try:
                value = json.loads(text) if text is not None else None
            except json.JSONDecodeError:
                value = None
            if isinstance(value, Mapping) and any(path[-1:] == ("unread_guard_kinds",) and bool(node) for path, node in _config_nodes(value)):
                unread_configured = True
        if path.suffix != ".py" or len(sources) >= _MAX_SOURCE_FILES:
            continue
        text = _read(path, task_dir, 256 * 1024)
        if text is None:
            continue
        sources.append(text)
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        if not _plugin_ast_guard(tree):
            findings.append(make_finding("strict-coord-guard", f"plugin load order is inconsistent in {rel}", label))
        if re.search(r"def\s+(?:post_claim|valid_lease_target|validate_claim|normalize_claim)\b", text) and not _claim_guarded(text):
            findings.append(make_finding("strict-coord-guard", f"claim paths lack traversal, absolute-path, and colon normalization in {rel}", label))
    if unread_configured:
        combined = "\n".join(sources)
        guarded = "unread" in combined and ("raise" in combined or "Reject" in combined) and any(word in combined for word in ("commit", "handoff", "report"))
        if not guarded:
            findings.append(make_finding("strict-coord-guard", "unread guards must fail closed on protected transitions", label))


def check_strict_isolation(task_dir: Path, label: str, findings: list[dict[str, Any]]) -> None:
    files = _task_files(task_dir)
    doc = _load_toml(task_dir)
    if doc is not None:
        _check_verifier(doc, task_dir, label, findings)
        _check_agent_network(doc, label, findings)
        _check_process(doc, label, findings)
        _check_agents(doc, task_dir, label, findings)
        _check_config(doc, label, findings)
    check_strict_compose(task_dir, label, findings)
    _check_root_compose(task_dir, label, findings)
    for path, rel in files:
        if _is_dockerfile(path):
            _check_dockerfile(path, rel, task_dir, label, findings)
    _check_dockerignores(files, task_dir, label, findings)
    _check_secret_files(files, task_dir, label, findings)
    _check_git_hooks(files, task_dir, label, findings)
    _coordination_sources(files, task_dir, label, findings)
