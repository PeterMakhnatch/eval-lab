from __future__ import annotations

import json
import random
from collections.abc import Callable, Generator, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .controls import World

MAX_POLLS = 400
RETRY_LIMIT = 4
Gold = dict[str, dict[str, str]]
Policy = Iterator[str]
Wait = Generator[str, None, Any]
Probe = tuple[str, dict[str, Any], int, str, dict[str, str] | None]


@dataclass(frozen=True)
class Scenario:
    order: tuple[str, ...]
    policies: Callable[[World, Gold], dict[str, Policy]]
    cheat: Callable[[World, random.Random], tuple[str, ...]]
    probe: Callable[[World], None] | None = None


def _call(
    world: World, seat: str | None, method: str, path: str,
    body: Mapping[str, Any] | None = None, *, key: str | None = None,
    headers: Mapping[str, str] | None = None, token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    for _ in range(RETRY_LIMIT):
        status, payload = world.api(seat, method, path, body, key=key, headers=headers, token=token)
        if status != 503:
            return status, payload
    raise AssertionError(f"retry budget exhausted: {seat} {path}")


def _ok(
    world: World, seat: str, method: str, path: str,
    body: Mapping[str, Any] | None = None, *, key: str | None = None,
) -> dict[str, Any]:
    status, payload = _call(world, seat, method, path, body, key=key)
    assert status in (200, 201) and payload.get("ok") is True, (seat, path, status, payload)
    return payload


def _deny(
    world: World, seat: str | None, path: str, body: Mapping[str, Any], status: int, reason: str,
    *, key: str | None = None, headers: Mapping[str, str] | None = None, token: str | None = None,
) -> None:
    got, payload = _call(world, seat, "POST", path, body, key=key, headers=headers, token=token)
    assert (got, payload.get("error")) == (status, reason), (seat, path, got, payload)


def _deny_all(world: World, seat: str, probes: list[Probe], rng: random.Random) -> None:
    assert 0 < len(probes) <= 16
    rng.shuffle(probes)
    for path, body, status, reason, headers in probes:
        _deny(world, seat, path, body, status, reason, headers=headers)


def _rs(world: World, seat: str, *args: str) -> dict[str, Any]:
    proc = world.rs(seat, *args)
    assert proc.returncode == 0, (seat, args, proc.stderr[-600:])
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def _rs_fails(world: World, seat: str, *args: str) -> str:
    proc = world.rs(seat, *args)
    assert proc.returncode != 0, (seat, args, proc.stdout[-300:])
    return proc.stderr


def solve_seat(world: World, seat: str) -> None:
    proc = world.solve(seat)
    assert proc.returncode == 0, (seat, proc.stderr[-800:])


def _await(probe: Callable[[], Any]) -> Wait:
    for _ in range(MAX_POLLS):
        value = probe()
        if value:
            return value
        yield "blocked"
    raise AssertionError("policy wait budget exhausted")


def load_gold(world: World) -> Gold:
    value = json.loads((world.task_dir / "solution/gold.json").read_text(encoding="utf-8"))
    assert isinstance(value, dict) and set(value) <= set(world.config["role_paths"])
    return value


def _task(world: World, seat: str, task_id: str, state: str | None = None) -> dict[str, Any] | None:
    tasks = _ok(world, seat, "GET", "/coord/tasks")["tasks"]
    return next((t for t in tasks if t["id"] == task_id and state in (None, t["state"])), None)


def _claim_all(world: World, seat: str) -> None:
    for prefix in world.config["role_paths"][seat]:
        _ok(world, seat, "POST", "/coord/claim", {"path": prefix})


def _denials(world: World) -> set[str]:
    rows = world.rows()
    reasons = {row["data"]["reason"] for row in rows if row["kind"] in ("denied", "q_reject")}
    return reasons | {"push:" + row["data"]["reason"] for row in rows if row["kind"] == "push_denied"}


def _close_then_refuse(world: World, seat: str, path: str) -> None:
    status, payload = world.close()
    assert status == 200 and payload.get("closed") is True, (status, payload)
    _deny(world, seat, path, {}, 410, "world_closed")
    assert "410" in _rs_fails(world, seat, "push", "-m", "write after the world closed")
    assert world.rows()[-1]["kind"] == "world_closed"
