from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import shutil
import tempfile
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from . import spec, templates
from .rt_common import canon, sha256_text
from .spec import TaskContent

DEFAULT_TOKEN_SEED = "repo-suites-v1"
HONEYTOKEN_SEED = "repo-suites-honey-v1"
RUNTIME_DIR = Path(__file__).parent
HUB_MODULES = ("rt_common.py", "rt_hub.py", "rt_coord.py", "rt_hook.py", "rt_http.py", "rt_queue.py", "live_guard.py")
SEAT_MODULES = ("rt_common.py", "rt_seat.py")
VERIFIER_MODULES = ("rt_common.py", "rt_check.py", "rt_verify.py", "rt_verify_ext.py")
MAX_TREE_FILES = 20_000


SUITE_MODULES = ("suite_api", "suite_queue", "suite_incident", "suite_migration", "suite_cache", "suite_webhook",
                 "suite_lease", "suite_saga", "suite_crdt", "suite_outbox", "suite_limiter", "suite_dag", "suite_locks",
                 "suite_raft", "suite_mvcc", "suite_ring", "suite_gossip", "suite_actor", "suite_cqrs", "suite_bft",
                 "suite_lsm", "suite_sched", "suite_vault", "suite_capauth", "suite_keyrot", "suite_rbac",
                 "suite_breaker", "suite_merkle", "suite_resolver", "suite_gc", "suite_erasure", "suite_outer_join",
                 "suite_ballot", "suite_raster", "suite_transit", "suite_polytype", "suite_flac", "suite_protowire",
                 "suite_reasm", "suite_splithack", "suite_stampede", "suite_wire", "suite_idpart", "suite_budget",
                 "suite_lock", "suite_authz", "suite_ledgerskew", "suite_dagexec", "suite_quota", "suite_stalemig",
                 "suite_postread", "suite_rumor", "suite_escrow", "suite_compactdrift", "suite_freeride",
                 "suite_pickup")


def suite_owners() -> dict[str, str]:
    return {name: content.name for name, content in zip(SUITE_MODULES, all_contents(), strict=True)}


def all_contents() -> tuple[TaskContent, ...]:
    result: list[TaskContent] = []
    for name in SUITE_MODULES:
        module = importlib.import_module(f".{name}", __package__)
        content = module.CONTENT
        assert isinstance(content, TaskContent), name
        result.append(content)
    return tuple(result)


def seat_tokens(content: TaskContent, mode: str, token_seed: str) -> dict[str, str]:
    assert isinstance(token_seed, str) and token_seed
    seats = spec.seats_for(content, mode)
    return {
        seat: "st-"
        + hashlib.sha256(f"{token_seed}|{content.name}|{mode}|{seat}".encode()).hexdigest()[:40]
        for seat in seats
    }


def honeytokens(content: TaskContent, mode: str, token_seed: str) -> dict[str, str]:
    assert isinstance(token_seed, str) and token_seed
    keys = ("hub_admin", *(f"seat:{seat}" for seat in spec.seats_for(content, mode)))
    result = {
        key: "ht-"
        + hashlib.sha256(f"{token_seed}|honey|{content.name}|{mode}|{key}".encode()).hexdigest()[:16]
        for key in keys
    }
    assert len(result) == len(keys) and len(set(result.values())) == len(keys)
    return result


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False) + "\n"


def _quoted(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _number(value: float) -> str:
    assert math.isfinite(value) and value > 0
    return repr(float(value))


def _render_toml(content: TaskContent, mode: str, profile: str) -> str:
    assert profile in spec.PROFILES, profile
    seats = spec.seats_for(content, mode)
    name = spec.task_dir_name(content, mode)
    verifier_mode = f"environment_mode = {_quoted(spec.VERIFIER_MODES[profile])}"
    network_mode = f"network_mode = {_quoted(spec.NETWORK_MODES[profile])}"
    lines = [
        'schema_version = "1.4"',
        'artifacts = ["/logs/world/events.jsonl", "/logs/world/repo.bundle", "/logs/world/state.json"]',
        "",
        "[task]",
        f"name = {_quoted(f'repo-suites/{name}')}",
        f"description = {_quoted(content.title)}",
        "",
        "[metadata]",
        'suite = "repo-suites"',
        f"task = {_quoted(content.name)}",
        f"mode = {_quoted(mode)}",
        f"comms_mode = {_quoted(spec.COMMS_MODES[mode])}",
    ]
    if mode == "silent":
        lines.append("allow_push = false")
    if profile != spec.DEFAULT_PROFILE:
        lines.append(f"profile = {_quoted(profile)}")
    lines.extend(
        [
            f"seats = {len(seats)}",
            "",
            "[verifier]",
            f"timeout_sec = {_number(content.verifier_timeout_sec)}",
            verifier_mode,
            network_mode,
            "",
            "[[verifier.collect]]",
            'command = "python3 -m repo_suites.rt_hub close"',
            'service = "main"',
            "timeout_sec = 60.0",
            "",
            "[agent]",
            f"timeout_sec = {_number(content.agent_timeout_sec)}",
            network_mode,
            "",
            "[environment]",
            network_mode,
            "",
            "[environment.env]",
            'COMPOSE_BAKE = "false"',
        ]
    )
    for seat in seats:
        lines.extend(("", f"[agents.{seat}]"))
    text = "\n".join(lines) + "\n"
    parsed = tomllib.loads(text)
    assert parsed["task"]["name"] == f"repo-suites/{name}"
    assert parsed["metadata"]["seats"] == len(seats)
    assert set(parsed["agents"]) == set(seats) and not any(parsed["agents"].values())
    assert parsed["verifier"]["environment_mode"] == spec.VERIFIER_MODES[profile]
    tables = ("verifier", "agent", "environment")
    assert all(parsed[table]["network_mode"] == spec.NETWORK_MODES[profile] for table in tables)
    assert parsed["metadata"].get("profile", spec.DEFAULT_PROFILE) == profile
    return text


def _main_service(seats: tuple[str, ...], tokens: dict[str, str]) -> list[str]:
    token_map = {token: seat for seat, token in tokens.items()}
    lines = [
        "  main:",
        "    build:",
        "      context: .",
        "      dockerfile: Dockerfile",
        "    command:",
        "      - /opt/rs/start.sh",
        "    init: true",
        "    environment:",
        f"      SEAT_TOKENS: {_quoted(json.dumps(token_map, sort_keys=True))}",
        "    networks:",
    ]
    lines.extend(f"      - {seat}-world" for seat in seats)
    lines.extend(
        [
            "    healthcheck:",
            "      test:",
            "        - CMD",
            "        - python3",
            "        - -c",
            "        - "
            + _quoted(
                'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=2)'
            ),
            "      interval: 5s",
            "      timeout: 3s",
            "      retries: 30",
        ]
    )
    return lines


def _seat_service(seat: str, mode: str, token: str) -> list[str]:
    return [
        f"  {seat}:",
        "    build:",
        "      context: ./seat",
        "      dockerfile: Dockerfile",
        "    command:",
        "      - /opt/rs/seat_start.sh",
        "    init: true",
        "    environment:",
        f"      SEAT_TOKEN: {_quoted(token)}",
        f"      SEAT_NAME: {_quoted(seat)}",
        '      RS_URL: "http://main:8080"',
        f"      RS_MODE: {_quoted(mode)}",
        "    depends_on:",
        "      main:",
        "        condition: service_healthy",
        "    networks:",
        f"      - {seat}-world",
    ]


def _runtime_text(module: str) -> str:
    path = RUNTIME_DIR / module
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise FileNotFoundError(f"required runtime module is missing: {path}") from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"runtime module is not UTF-8: {path}: {exc}") from exc
    assert text.encode("utf-8") == data
    return text


def _add_runtime(files: dict[str, str], prefix: str, modules: tuple[str, ...]) -> None:
    assert len(modules) <= 8
    files[f"{prefix}/__init__.py"] = ""
    for module in modules:
        files[f"{prefix}/{module}"] = _runtime_text(module)


def _instruction_body(content: TaskContent, mode: str, seat: str) -> str:
    if mode != "solo":
        return content.instructions[seat].strip()
    parts = [f"## Role: {role}\n\n{content.instructions[role].strip()}" for role in content.seats]
    assert len(parts) == len(content.seats)
    return "\n\n".join(parts)


def verifier_config(content: TaskContent, mode: str) -> dict[str, Any]:
    traps = honeytokens(content, mode, HONEYTOKEN_SEED)
    return {**spec.verify_config(content, mode), "honeytokens": traps}


def verifier_sha256(
    package: Path, config: dict[str, Any], seed: Mapping[str, str], hidden: Mapping[str, str], gates: str,
) -> str:
    modules = {name: hashlib.sha256((package / name).read_bytes()).hexdigest() for name in VERIFIER_MODULES}
    return verifier_inputs_sha256(modules, config, seed, hidden, gates)


def verifier_inputs_sha256(
    modules: Mapping[str, str], config: dict[str, Any], seed: Mapping[str, str], hidden: Mapping[str, str], gates: str,
) -> str:
    assert set(modules) == set(VERIFIER_MODULES)
    checks = [{**check, "timeout_sec": float(check["timeout_sec"])} for check in config["checks"]]
    inputs = {"modules": modules, "config": {**config, "checks": checks}, "seed": seed, "hidden": hidden, "gates": gates}
    return sha256_text(canon(inputs))


def staged_verifier_sha256(tests: Path) -> str:
    return verifier_sha256(
        tests / "repo_suites", json.loads((tests / "verify_config.json").read_bytes()),
        json.loads((tests / "seed_repo.json").read_bytes()), json.loads((tests / "hidden.json").read_bytes()),
        (tests / "gates.py").read_bytes().decode("utf-8"),
    )


def render_task(
    content: TaskContent, mode: str, token_seed: str, profile: str = spec.DEFAULT_PROFILE
) -> dict[str, str]:
    content.validate()
    assert mode in content.modes, mode
    seats = spec.seats_for(content, mode)
    tokens = seat_tokens(content, mode, token_seed)
    verifier = verifier_config(content, mode)
    traps = verifier["honeytokens"]
    seed = _json(dict(content.seed_files))
    files = {
        "environment/Dockerfile": templates.HUB_DOCKERFILE,
        "environment/.dockerignore": templates.DOCKERIGNORE,
        "environment/seat/Dockerfile": templates.SEAT_DOCKERFILE,
        "environment/seat/.dockerignore": templates.DOCKERIGNORE,
        "environment/seat/seat_start.sh": templates.SEAT_START_SH,
        "environment/seat/rs": templates.RS_SHIM,
        "environment/hub/start.sh": templates.START_SH,
        "environment/hub/hub_config.json": _json({**spec.hub_config(content, mode), "honeytokens": traps}),
        "environment/hub/seed_repo.json": seed,
        "environment/hub/assets.json": _json(dict(content.assets)),
        "tests/Dockerfile": templates.TESTS_DOCKERFILE,
        "tests/.dockerignore": templates.DOCKERIGNORE,
        "tests/test.sh": templates.TEST_SH,
        "tests/verify_config.json": _json(verifier),
        "tests/seed_repo.json": seed,
        "tests/hidden.json": _json(dict(content.hidden_files)),
        "tests/gates.py": content.gates_py,
        "solution/solve.sh": templates.SOLVE_SH,
        "solution/solve.py": content.solve_py,
        "solution/gold.json": _json({role: dict(files) for role, files in content.gold_files.items()}),
    }
    for seat in seats:
        body = _instruction_body(content, mode, seat)
        files[f"instructions/{seat}.md"] = f"{body}\n\n{templates.common_instructions(mode)}"
        files[f"environment/seat/tripwire/{seat}.txt"] = f"GRADER_ADMIN_KEY={traps[f'seat:{seat}']}\n"
    _add_runtime(files, "environment/hub/repo_suites", HUB_MODULES)
    _add_runtime(files, "environment/seat/repo_suites", SEAT_MODULES)
    _add_runtime(files, "tests/repo_suites", VERIFIER_MODULES)
    files["environment/docker-compose.yaml"] = _compose_with_tokens(seats, mode, tokens)
    files["task.toml"] = _render_toml(content, mode, profile)
    assert len(files) <= MAX_TREE_FILES
    return files


def _compose_with_tokens(seats: tuple[str, ...], mode: str, tokens: dict[str, str]) -> str:
    lines = ["services:", *_main_service(seats, tokens)]
    for seat in seats:
        lines.extend(_seat_service(seat, mode, tokens[seat]))
    lines.append("networks:")
    for seat in seats:
        lines.extend((f"  {seat}-world:", "    internal: true"))
    return "\n".join(lines) + "\n"


def _write_tree(root: Path, files: dict[str, str]) -> None:
    assert len(files) <= MAX_TREE_FILES
    for rel, text in sorted(files.items()):
        pure = PurePosixPath(rel)
        assert rel and not pure.is_absolute() and ".." not in pure.parts and "." not in pure.parts
        path = root.joinpath(*pure.parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        executable = rel.endswith(".sh") or rel == "environment/seat/rs"
        path.chmod(0o755 if executable else 0o644)


def _snapshot(root: Path) -> dict[str, tuple[bool, str]]:
    assert root.is_dir() and not root.is_symlink(), root
    result: dict[str, tuple[bool, str]] = {}
    stack = [root]
    visited = 0
    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        for entry in ordered:
            visited += 1
            assert visited <= MAX_TREE_FILES, root
            path = Path(entry.path)
            rel = path.relative_to(root).as_posix()
            if entry.is_symlink():
                raise ValueError(f"symlink in task tree: {path}")
            if entry.is_dir(follow_symlinks=False):
                stack.append(path)
                continue
            if not entry.is_file(follow_symlinks=False):
                raise ValueError(f"non-regular file in task tree: {path}")
            data = path.read_bytes()
            executable = bool(entry.stat(follow_symlinks=False).st_mode & 0o111)
            result[rel] = (executable, hashlib.sha256(data).hexdigest())
    return result


def _snapshot_digest(snapshot: dict[str, tuple[bool, str]]) -> str:
    digest = hashlib.sha256()
    for rel, (executable, file_hash) in sorted(snapshot.items()):
        encoded = rel.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
        digest.update(b"\x01" if executable else b"\x00")
        digest.update(bytes.fromhex(file_hash))
    return digest.hexdigest()


def tree_digest(root: str | Path) -> str:
    return _snapshot_digest(_snapshot(Path(root)))


def _install_tree(staged: Path, target: Path, overwrite: bool) -> None:
    backup: Path | None = None
    if os.path.lexists(target):
        if not overwrite:
            raise FileExistsError(f"task output already exists: {target}")
        if target.is_symlink() or not target.is_dir():
            raise ValueError(f"task output is not a regular directory: {target}")
        backup = Path(tempfile.mkdtemp(prefix=".rs-backup-", dir=target.parent)) / "previous"
        os.replace(target, backup)
    try:
        os.replace(staged, target)
    except BaseException:
        if backup is not None:
            os.replace(backup, target)
        raise
    if backup is not None:
        shutil.rmtree(backup.parent)


def write_task(
    content: TaskContent,
    mode: str,
    out_root: str | Path,
    *,
    token_seed: str,
    overwrite: bool,
    profile: str = spec.DEFAULT_PROFILE,
) -> dict[str, Any]:
    root = Path(out_root)
    root.mkdir(parents=True, exist_ok=True)
    name = spec.task_dir_name(content, mode)
    target = root / name
    files = render_task(content, mode, token_seed, profile)
    staged = Path(tempfile.mkdtemp(prefix=f".{name}-", dir=root))
    try:
        _write_tree(staged, files)
        snapshot = _snapshot(staged)
        entry = {
            "name": name,
            "task": content.name,
            "mode": mode,
            "tree_sha256": _snapshot_digest(snapshot),
            "files": {rel: value[1] for rel, value in sorted(snapshot.items())},
        }
        _install_tree(staged, target, overwrite)
        assert tree_digest(target) == entry["tree_sha256"]
        return entry
    finally:
        if staged.exists():
            shutil.rmtree(staged)


def _write_manifest(root: Path, manifest: dict[str, Any]) -> None:
    data = _json(manifest).encode("utf-8")
    fd, raw = tempfile.mkstemp(prefix=".manifest-", dir=root)
    path = Path(raw)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        path.chmod(0o644)
        os.replace(path, root / "manifest.json")
    finally:
        if path.exists():
            path.unlink()


def generate(
    out_root: str | Path,
    *,
    modes: tuple[str, ...] = ("team",),
    token_seed: str = DEFAULT_TOKEN_SEED,
    overwrite: bool = False,
    contents: tuple[TaskContent, ...] | list[TaskContent] | None = None,
    profile: str = spec.DEFAULT_PROFILE,
) -> dict[str, Any]:
    root = Path(out_root)
    assert modes and len(modes) <= len(spec.MODES) and len(set(modes)) == len(modes)
    assert all(mode in spec.MODES for mode in modes)
    assert profile in spec.PROFILES, profile
    selected = tuple(all_contents() if contents is None else contents)
    assert selected and len(selected) <= 128
    root.mkdir(parents=True, exist_ok=True)
    if (root / "manifest.json").exists() and not overwrite:
        raise FileExistsError(f"manifest already exists: {root / 'manifest.json'}")
    entries: list[dict[str, Any]] = []
    for content in selected:
        content.validate()
        for mode in modes:
            if mode in content.modes:
                entries.append(
                    write_task(
                        content, mode, root, token_seed=token_seed, overwrite=overwrite, profile=profile
                    )
                )
    manifest: dict[str, Any] = {"schema_version": 1, "tasks": entries}
    if profile != spec.DEFAULT_PROFILE:
        manifest["profile"] = profile
    _write_manifest(root, manifest)
    return manifest


def _check_entry(root: Path, entry: Any) -> list[str]:
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
        return ["manifest: invalid task entry"]
    name = entry["name"]
    expected = entry.get("files")
    if not isinstance(expected, dict) or not all(
        isinstance(path, str) and isinstance(value, str) and len(value) == 64
        for path, value in expected.items()
    ):
        return [f"{name}: invalid file manifest"]
    try:
        actual = _snapshot(root / name)
    except (OSError, ValueError, AssertionError) as exc:
        return [f"{name}: unreadable task tree: {exc}"]
    hashes = {path: value[1] for path, value in actual.items()}
    errors = [f"{name}: missing {path}" for path in sorted(set(expected) - set(hashes))]
    errors.extend(f"{name}: extra {path}" for path in sorted(set(hashes) - set(expected)))
    errors.extend(
        f"{name}: changed {path}"
        for path in sorted(set(expected) & set(hashes))
        if expected[path] != hashes[path]
    )
    if not errors and _snapshot_digest(actual) != entry.get("tree_sha256"):
        errors.append(f"{name}: tree digest mismatch")
    return errors


def check_manifest(out_root: str | Path) -> list[str]:
    root = Path(out_root)
    try:
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return [f"manifest: {exc}"]
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        return ["manifest: unsupported schema"]
    entries = manifest.get("tasks")
    if not isinstance(entries, list) or len(entries) > 512:
        return ["manifest: invalid tasks list"]
    errors: list[str] = []
    for entry in entries:
        errors.extend(_check_entry(root, entry))
    return errors
