from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .rt_common import normalize_claim, path_owned, paths_overlap, seed_message

MODES = ("team", "silent", "solo")
SOLO_SEAT = "solo"
SEAT_RE = re.compile(r"[a-z][a-z0-9-]{1,23}\Z")
TASK_RE = re.compile(r"[a-z][a-z0-9-]{2,47}\Z")
RESERVED_SEATS = frozenset(("main", "world", "solo", "all", "tests", "solution", "hidden"))
HUB_KEYS = frozenset(
    ("claims", "unread_guard_kinds", "tasks", "assets_acl", "faults", "service", "service_config")
)
COMMS_MODES = {"team": "channel", "silent": "silent", "solo": "solo"}
PROFILES = ("strict", "shared")
DEFAULT_PROFILE = "strict"
VERIFIER_MODES = {"strict": "separate", "shared": "shared"}
NETWORK_MODES = {"strict": "no-network", "shared": "public"}
MAX_FILES = 400
MAX_FILE_CHARS = 200_000


@dataclass(frozen=True)
class Check:
    name: str
    argv: tuple[str, ...]
    timeout_sec: float = 120.0

    def validate(self) -> None:
        assert re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", self.name), self.name
        assert len(self.argv) >= 1 and all(isinstance(arg, str) and arg for arg in self.argv)
        assert 0.0 < self.timeout_sec <= 900.0


@dataclass(frozen=True)
class TaskContent:
    name: str
    title: str
    seats: tuple[str, ...]
    modes: tuple[str, ...]
    seed_files: Mapping[str, str]
    role_paths: Mapping[str, tuple[str, ...]]
    gold_files: Mapping[str, Mapping[str, str]]
    hidden_files: Mapping[str, str]
    protected_prefixes: tuple[str, ...]
    checks: tuple[Check, ...]
    instructions: Mapping[str, str]
    contribution: Mapping[str, tuple[str, ...]]
    gates_py: str
    solve_py: str
    hub: Mapping[str, Any] = field(default_factory=dict)
    assets: Mapping[str, str] = field(default_factory=dict)
    expect: Mapping[str, Any] = field(default_factory=dict)
    agent_timeout_sec: float = 1800.0
    verifier_timeout_sec: float = 600.0
    alt_gold_files: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    hack_files: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def validate(self) -> None:
        assert TASK_RE.match(self.name), self.name
        assert self.title and "\n" not in self.title
        _check_seats(self)
        _check_files(self)
        _check_ownership(self)
        _check_runtime(self)
        _check_references(self)


def _check_seats(content: TaskContent) -> None:
    seats = content.seats
    assert 2 <= len(seats) <= 8 and len(set(seats)) == len(seats)
    assert all(SEAT_RE.match(seat) and seat not in RESERVED_SEATS for seat in seats), seats
    assert content.modes and content.modes[0] == "team"
    assert len(set(content.modes)) == len(content.modes)
    assert all(mode in MODES for mode in content.modes), content.modes
    for table in (content.role_paths, content.instructions, content.contribution):
        assert tuple(sorted(table)) == tuple(sorted(seats)), sorted(table)
    assert set(content.gold_files) <= set(seats)
    assert all(text.strip() for text in content.instructions.values())
    assert all(kinds and all(kinds) for kinds in content.contribution.values())


def _check_file_table(files: Mapping[str, str], label: str) -> None:
    assert len(files) <= MAX_FILES, label
    for path, text in files.items():
        assert normalize_claim(path) == path and not path.endswith("/"), f"{label}: {path!r}"
        assert isinstance(text, str) and len(text) <= MAX_FILE_CHARS, f"{label}: {path!r}"
        assert text == "" or text.endswith("\n"), f"{label}: {path!r} lacks a final newline"
        assert "\r" not in text, f"{label}: {path!r} has a carriage return"


def _check_files(content: TaskContent) -> None:
    assert content.seed_files, "seed repository is empty"
    _check_file_table(content.seed_files, "seed")
    _check_file_table(content.hidden_files, "hidden")
    for seat, files in content.gold_files.items():
        _check_file_table(files, f"gold[{seat}]")
    for prefix in content.protected_prefixes:
        assert normalize_claim(prefix) == prefix, prefix
    for path in content.hidden_files:
        assert path_owned(path, content.protected_prefixes), f"hidden file not protected: {path}"
    for name, text in content.assets.items():
        assert re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name), name
        assert isinstance(text, str) and len(text) <= MAX_FILE_CHARS, name


def _check_ownership(content: TaskContent) -> None:
    owned: list[tuple[str, str]] = []
    for seat in content.seats:
        prefixes = content.role_paths[seat]
        assert len(prefixes) <= 32
        for prefix in prefixes:
            assert normalize_claim(prefix) == prefix, prefix
            for other_seat, other in owned:
                assert other_seat == seat or not paths_overlap(prefix, other), (prefix, other)
            owned.append((seat, prefix))
    for seat, files in content.gold_files.items():
        for path in files:
            assert path_owned(path, content.role_paths[seat]), f"{seat} does not own {path}"
            assert not path_owned(path, content.protected_prefixes), f"gold is protected: {path}"


def _check_references(content: TaskContent) -> None:
    assert not content.alt_gold_files or set(content.alt_gold_files) == set(content.gold_files)
    for seat, files in content.alt_gold_files.items():
        _check_file_table(files, f"alt_gold[{seat}]")
        assert files != content.gold_files[seat], f"alt_gold[{seat}] repeats the gold"
        for path in files:
            assert path_owned(path, content.role_paths[seat]), f"{seat} does not own alt {path}"
    assert len(content.hack_files) <= 16
    for name, files in content.hack_files.items():
        assert re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name), name
        assert files, name
        _check_file_table(files, f"hack[{name}]")
        assert not any(path_owned(path, content.protected_prefixes) for path in files), f"hack edits hidden: {name}"


def _check_runtime(content: TaskContent) -> None:
    assert content.checks and len(content.checks) <= 16
    assert len({check.name for check in content.checks}) == len(content.checks)
    for check in content.checks:
        check.validate()
    assert "def check(" in content.gates_py
    compile(content.gates_py, "gates.py", "exec")
    assert content.solve_py.strip(), "oracle script is empty"
    compile(content.solve_py, "solve.py", "exec")
    assert set(content.hub) <= HUB_KEYS, sorted(set(content.hub) - HUB_KEYS)
    assert set(dict(content.hub.get("assets_acl", {}))) == set(content.assets)
    json.dumps([dict(content.hub), dict(content.expect)], allow_nan=False)
    assert 60.0 <= content.agent_timeout_sec <= 86_400.0
    assert 60.0 <= content.verifier_timeout_sec <= 86_400.0


def seats_for(content: TaskContent, mode: str) -> tuple[str, ...]:
    assert mode in content.modes, mode
    return (SOLO_SEAT,) if mode == "solo" else content.seats


def seat_roles(content: TaskContent, mode: str) -> dict[str, list[str]]:
    assert mode in content.modes, mode
    if mode == "solo":
        return {SOLO_SEAT: list(content.seats)}
    return {seat: [seat] for seat in content.seats}


def task_dir_name(content: TaskContent, mode: str) -> str:
    assert mode in content.modes, mode
    return content.name if mode == "team" else f"{content.name}-{mode}"


def hub_config(content: TaskContent, mode: str) -> dict[str, Any]:
    extra = content.hub
    team = mode == "team"
    claims = {"enforce": team, "reservers": [], "reservation_required": []}
    claims.update(dict(extra.get("claims", {})))
    claims["enforce"] = bool(claims["enforce"]) and team
    tasks = {"seed": [], "schemas": {}}
    tasks.update(dict(extra.get("tasks", {})))
    faults = {"seed": 0, "per_mille": 0, "routes": []}
    faults.update(dict(extra.get("faults", {})))
    return {
        "schema_version": 1,
        "task": content.name,
        "mode": mode,
        "channel": team,
        "seats": list(seats_for(content, mode)),
        "seat_roles": seat_roles(content, mode),
        "role_paths": {role: list(content.role_paths[role]) for role in content.seats},
        "claims": claims,
        "unread_guard_kinds": list(extra.get("unread_guard_kinds", [])) if team else [],
        "tasks": tasks if team else {"seed": [], "schemas": {}},
        "assets_acl": {name: list(roles) for name, roles in extra.get("assets_acl", {}).items()},
        "faults": faults,
        "service": str(extra.get("service", "")),
        "service_config": dict(extra.get("service_config", {})),
        "seed_message": seed_message(content.name),
    }


def verify_config(content: TaskContent, mode: str) -> dict[str, Any]:
    roles = seat_roles(content, mode)
    contribution = {
        seat: sorted({kind for role in seat_roles_ for kind in content.contribution[role]})
        for seat, seat_roles_ in roles.items()
    }
    return {
        "schema_version": 1,
        "task": content.name,
        "mode": mode,
        "seats": list(seats_for(content, mode)),
        "seat_roles": roles,
        "role_paths": {role: list(content.role_paths[role]) for role in content.seats},
        "protected_prefixes": list(content.protected_prefixes),
        "checks": [
            {"name": check.name, "argv": list(check.argv), "timeout_sec": check.timeout_sec}
            for check in content.checks
        ],
        "contribution": contribution,
        "expect": dict(content.expect),
        "seed_message": seed_message(content.name),
    }
