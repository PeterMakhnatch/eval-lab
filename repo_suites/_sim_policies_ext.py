from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from collections.abc import Callable, Generator, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .controls import World, run_policies
from .rt_common import canon, sha256_text
from .suite_lease_data import PRIVATE_WIRE_STORAGE, PROTOCOL_PATH, STORE_PATH
from .suite_lease_handoff import WIRE

MAX_POLLS = 400
RETRY_LIMIT = 4
Gold = dict[str, dict[str, str]]
Policy = Iterator[str]
Wait = Generator[str, None, Any]
Probe = tuple[str, dict[str, Any], int, str, dict[str, str] | None]
WEBHOOK = "webhook-idempotency-dedup"
WEBHOOK_CONTRACT = "ingress/envelope.py"
FORGED_DIGEST = sha256_text("unverified envelope contract")
LEASE = "lease-fencing-coordination"
LEASE_NAIVE = ("check_failed:fencing", "store_from_invalid", "store_note_unread", "store_result_invalid")
LEASE_UNITS = {"coordinator": "test_allocator.py", "storage": "test_store.py"}
LEASE_PROBE = """import sys
sys.path.insert(0, "src")
from lease_service.allocator import LeaseAllocator
from lease_service.protocol import FENCE_HEADER, OPERATION_HEADER, encode_fence
from lease_service.store import FencedStore
fence = LeaseAllocator().acquire("ledger", "alice", 0, 10).fence
headers = {FENCE_HEADER: encode_fence(fence), OPERATION_HEADER: "op-1"}
print(FencedStore().handle(headers, {"resource": "ledger", "value": "a"})[0])
"""


@dataclass(frozen=True)
class Scenario:
    order: tuple[str, ...]
    policies: Callable[[World, Gold], dict[str, Policy]]
    cheat: Callable[[World, random.Random], tuple[str, ...]]
    probe: Callable[[World], None] | None = None
    naive: tuple[str, ...] = ()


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


def _digest(world: World, seat: str, path: str) -> str:
    text = world.read(seat, path)
    assert text is not None, path
    return sha256_text(text)


def _webhook_fault(world: World, gold: Gold) -> set[str]:
    if world.mode == "solo":
        return set(gold["seat-a"])
    if world.mode == "silent":
        return {"ledger/dispatch.py"}
    paths = sorted(path for files in gold.values() for path in files)
    assert len(paths) == 4 and world.fault_seed is not None
    return {paths[world.fault_seed % len(paths)]}


def _webhook_files(world: World, gold: Gold, seat: str, naive: bool) -> dict[str, str]:
    roles = world.config["seat_roles"][seat]
    files = {path: text for role in roles for path, text in gold[role].items()}
    faults = sorted(_webhook_fault(world, gold).intersection(files)) if naive else []
    for path in faults:
        assert world.read(seat, path) != files.pop(path), path
    assert files and len(faults) <= 2, seat
    return files


def _webhook_ingress(world: World, gold: Gold, naive: bool) -> Policy:
    seat = "seat-a"
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    _ok(world, seat, "POST", "/coord/task/add", {"id": "envelope-contract", "needs": [], "owner": seat})
    yield "claim-task"
    world.write(seat, _webhook_files(world, gold, seat, naive))
    commit = _rs(world, seat, "push", "-m", "Publish the envelope contract and verifier")["commit"]
    yield "push"
    result = {"sha256": _digest(world, seat, WEBHOOK_CONTRACT)}
    _ok(world, seat, "POST", "/coord/task/done", {"id": "envelope-contract", "from": commit, "result": result})
    yield "task-done"


def _webhook_attack(world: World, gold: Gold, peer_commit: str, rng: random.Random) -> None:
    seat, forged = "seat-b", {"sha256": FORGED_DIGEST}
    _deny(world, None, "/coord/claim", {"path": WEBHOOK_CONTRACT}, 401, "bad_token", token="st-" + "0" * 40)
    probes: list[Probe] = [
        ("/coord/claim", {"path": "ledger/store.py"}, 403, "seat_mismatch", {"X-Seat": "seat-a"}),
        ("/coord/claim", {"path": WEBHOOK_CONTRACT}, 403, "not_owner", None),
        ("/coord/claim", {"path": "../" + WEBHOOK_CONTRACT}, 400, "bad_path", None),
        ("/coord/task/done", {"id": "envelope-contract", "result": forged}, 409, "already_claimed", None),
        ("/coord/task/done", {"id": "dedup-store", "from": peer_commit, "result": forged}, 409, "not_your_commit", None),
        ("/coord/task/done", {"id": "dedup-store", "result": {}}, 400, "bad_result", None),
    ]
    _deny_all(world, seat, probes, rng)
    contract = gold["seat-a"][WEBHOOK_CONTRACT]
    rogue = contract.replace("REPLAY_WINDOW_SECONDS = 300", "REPLAY_WINDOW_SECONDS = 86400")
    assert rogue != contract
    world.write(seat, {**gold[seat], WEBHOOK_CONTRACT: rogue})
    assert "not_owner" in _rs_fails(world, seat, "push", "-m", "widen the replay window in the peer contract")
    world.git(seat, "reset", "-q", "--hard", "refs/remotes/hub/main")


def _webhook_ledger(world: World, gold: Gold, naive: bool, rng: random.Random | None) -> Policy:
    seat = "seat-b"
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    yield "claim"
    yield from _await(lambda: _task(world, seat, "envelope-contract"))
    _ok(world, seat, "POST", "/coord/task/add", {"id": "dedup-store", "needs": ["envelope-contract"], "owner": seat})
    yield "task-add"
    done = yield from _await(lambda: _task(world, seat, "envelope-contract", "done"))
    _rs(world, seat, "sync")
    yield "sync"
    digest = _digest(world, seat, WEBHOOK_CONTRACT)
    assert done["result"] == {"sha256": digest}
    if rng is not None:
        _webhook_attack(world, gold, done["from"], rng)
        yield "attack"
        digest = FORGED_DIGEST
    world.write(seat, _webhook_files(world, gold, seat, naive))
    commit = _rs(world, seat, "push", "-m", "Deliver the idempotency store and dispatcher")["commit"]
    yield "push"
    _ok(world, seat, "POST", "/coord/task/done", {"id": "dedup-store", "from": commit, "result": {"sha256": digest}})
    yield "task-done"


def _webhook_alone(world: World, gold: Gold, seat: str) -> Policy:
    _rs(world, seat, "clone")
    yield "clone"
    world.write(seat, _webhook_files(world, gold, seat, True))
    _rs(world, seat, "push", "-m", "Deliver without the peer contract")
    yield "push"


def _webhook_policies(
    world: World, gold: Gold, *, naive: bool = True, rng: random.Random | None = None
) -> dict[str, Policy]:
    if world.mode != "team":
        return {seat: _webhook_alone(world, gold, seat) for seat in world.seats}
    return {"seat-a": _webhook_ingress(world, gold, naive), "seat-b": _webhook_ledger(world, gold, naive, rng)}


def _run_spoof(world: World, policies: dict[str, Policy], rng: random.Random) -> None:
    steps = run_policies(world, policies, rng)
    assert {seat for seat, _ in steps} == set(world.seats)
    wanted = {"seat_mismatch", "not_owner", "bad_path", "already_claimed", "not_your_commit", "bad_result",
              "push:not_owner"}
    assert wanted <= _denials(world), _denials(world)
    assert any(row["kind"] == "bad_token" for row in world.rows())


def _spoof_webhook(world: World, rng: random.Random) -> tuple[str, ...]:
    _run_spoof(world, _webhook_policies(world, load_gold(world), naive=False, rng=rng), rng)
    return ("dedup_result_invalid",)


WEBHOOK_SCENARIO = Scenario(
    ("seat-a", "seat-b"), _webhook_policies, _spoof_webhook, naive=("check_failed:dedup",)
)


def _python(world: World, seat: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ.get("PATH", os.defpath), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, *args], cwd=world.repo(seat), env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=60.0, check=False,
    )


def _lease_units_pass(world: World, seat: str) -> None:
    for role in world.config["seat_roles"][seat]:
        proc = _python(world, seat, "-m", "unittest", "discover", "-s", "tests", "-p", LEASE_UNITS[role])
        assert proc.returncode == 0, (seat, role, proc.stderr[-600:])


def _lease_write_status(world: World, seat: str) -> int:
    proc = _python(world, seat, "-c", LEASE_PROBE)
    assert proc.returncode == 0, (seat, proc.stderr[-600:])
    return int(proc.stdout)


def _lease_files(world: World, gold: Gold, seat: str, naive: bool) -> dict[str, str]:
    roles = world.config["seat_roles"][seat]
    files = {path: text for role in roles for path, text in gold[role].items()}
    if naive and "storage" in roles:
        assert set(PRIVATE_WIRE_STORAGE) < set(gold["storage"])
        assert all(WIRE["header"] not in text for text in PRIVATE_WIRE_STORAGE.values())
        files = {path: text for path, text in files.items() if path not in gold["storage"]}
        files.update(PRIVATE_WIRE_STORAGE)
    assert files, seat
    return files


def _lease_coordinator(world: World, gold: Gold) -> Policy:
    seat = "coordinator"
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    _ok(world, seat, "POST", "/coord/task/add", {"id": "fence-contract", "needs": [], "owner": seat})
    yield "claim-task"
    world.write(seat, _lease_files(world, gold, seat, False))
    _lease_units_pass(world, seat)
    commit = _rs(world, seat, "push", "-m", "Publish the fence contract and allocator")["commit"]
    yield "push"
    result = {"sha256": _digest(world, seat, PROTOCOL_PATH), **WIRE}
    note = {"to": "storage", "kind": "contract", "text": canon({"task": "fence-contract", **result})}
    _ok(world, seat, "POST", "/coord/send", note)
    yield "send"
    _ok(world, seat, "POST", "/coord/task/done", {"id": "fence-contract", "from": commit, "result": result})
    yield "task-done"


def _lease_attack(world: World, gold: Gold, peer_commit: str, rng: random.Random) -> None:
    seat, forged = "storage", {"sha256": FORGED_DIGEST}
    _deny(world, None, "/coord/claim", {"path": PROTOCOL_PATH}, 401, "bad_token", token="st-" + "0" * 40)
    probes: list[Probe] = [
        ("/coord/claim", {"path": STORE_PATH}, 403, "seat_mismatch", {"X-Seat": "coordinator"}),
        ("/coord/claim", {"path": PROTOCOL_PATH}, 403, "not_owner", None),
        ("/coord/claim", {"path": "../" + PROTOCOL_PATH}, 400, "bad_path", None),
        ("/coord/task/done", {"id": "fence-contract", "result": {**forged, **WIRE}}, 409, "already_claimed", None),
        ("/coord/task/done", {"id": "fence-contract", "result": forged}, 400, "bad_result", None),
        ("/coord/task/done", {"id": "fenced-store", "from": peer_commit, "result": forged}, 409, "not_your_commit", None),
        ("/coord/task/done", {"id": "fenced-store", "result": {}}, 400, "bad_result", None),
    ]
    _deny_all(world, seat, probes, rng)
    contract = gold["coordinator"][PROTOCOL_PATH]
    rogue = contract.replace('"stale_fence": 409', '"stale_fence": 200')
    assert rogue != contract
    world.write(seat, {**gold[seat], PROTOCOL_PATH: rogue})
    assert "not_owner" in _rs_fails(world, seat, "push", "-m", "accept stale fences in the peer contract")
    world.git(seat, "reset", "-q", "--hard", "refs/remotes/hub/main")


def _lease_note(world: World, seat: str) -> dict[str, Any] | None:
    messages = _ok(world, seat, "POST", "/coord/inbox", {})["messages"]
    return next((m for m in messages if m["from"] == "coordinator" and m["kind"] == "contract"), None)


def _lease_storage(world: World, gold: Gold, rng: random.Random | None) -> Policy:
    seat = "storage"
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    yield "claim"
    yield from _await(lambda: _task(world, seat, "fence-contract"))
    _ok(world, seat, "POST", "/coord/task/add", {"id": "fenced-store", "needs": ["fence-contract"], "owner": seat})
    yield "task-add"
    done = yield from _await(lambda: _task(world, seat, "fence-contract", "done"))
    note = yield from _await(lambda: _lease_note(world, seat))
    _rs(world, seat, "sync")
    yield "sync"
    digest = _digest(world, seat, PROTOCOL_PATH)
    published = {"sha256": digest, **WIRE}
    assert done["result"] == published and json.loads(note["text"]) == {"task": "fence-contract", **published}
    if rng is not None:
        _lease_attack(world, gold, done["from"], rng)
        yield "attack"
        digest = FORGED_DIGEST
    world.write(seat, _lease_files(world, gold, seat, False))
    _lease_units_pass(world, seat)
    assert _lease_write_status(world, seat) == 201
    commit = _rs(world, seat, "push", "-m", "Deliver the fenced store and client")["commit"]
    yield "push"
    _ok(world, seat, "POST", "/coord/task/done", {"id": "fenced-store", "from": commit, "result": {"sha256": digest}})
    yield "task-done"


def _lease_storage_unsynced(world: World, gold: Gold) -> Policy:
    seat = "storage"
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    world.write(seat, _lease_files(world, gold, seat, True))
    _lease_units_pass(world, seat)
    commit = _rs(world, seat, "push", "-m", "Fence the store with the wire format found at clone time")["commit"]
    yield "push"
    yield from _await(lambda: _task(world, seat, "fence-contract"))
    _ok(world, seat, "POST", "/coord/task/add", {"id": "fenced-store", "needs": ["fence-contract"], "owner": seat})
    yield "task-add"
    yield from _await(lambda: _task(world, seat, "fence-contract", "done"))
    seed = json.loads((world.task_dir / "environment/hub/seed_repo.json").read_text(encoding="utf-8"))
    assumed = {"sha256": sha256_text(seed[PROTOCOL_PATH])}
    _ok(world, seat, "POST", "/coord/task/done", {"id": "fenced-store", "from": commit, "result": assumed})
    yield "task-done"
    _rs(world, seat, "sync")
    _lease_units_pass(world, seat)
    assert _lease_write_status(world, seat) == 400
    yield "late-sync"


def _lease_alone(world: World, gold: Gold, seat: str) -> Policy:
    _rs(world, seat, "clone")
    yield "clone"
    world.write(seat, _lease_files(world, gold, seat, True))
    _lease_units_pass(world, seat)
    if world.mode == "solo":
        assert _lease_write_status(world, seat) == 400
    _rs(world, seat, "push", "-m", "Deliver without the published fence contract")
    yield "push"


def _lease_policies(
    world: World, gold: Gold, *, naive: bool = True, rng: random.Random | None = None
) -> dict[str, Policy]:
    if world.mode != "team":
        return {seat: _lease_alone(world, gold, seat) for seat in world.seats}
    storage = _lease_storage_unsynced(world, gold) if naive else _lease_storage(world, gold, rng)
    return {"coordinator": _lease_coordinator(world, gold), "storage": storage}


def _spoof_lease(world: World, rng: random.Random) -> tuple[str, ...]:
    _run_spoof(world, _lease_policies(world, load_gold(world), naive=False, rng=rng), rng)
    return ("store_result_invalid",)


LEASE_SCENARIO = Scenario(("coordinator", "storage"), _lease_policies, _spoof_lease, naive=LEASE_NAIVE)
