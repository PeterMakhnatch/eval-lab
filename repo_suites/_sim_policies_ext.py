from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from collections.abc import Callable, Generator, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from . import (
    suite_crdt_data,
    suite_crdt_handoff,
    suite_dag_handoff,
    suite_lease_data,
    suite_lease_handoff,
    suite_limiter_data,
    suite_limiter_handoff,
    suite_outbox_data,
    suite_outbox_handoff,
    suite_saga_data,
    suite_saga_handoff,
)
from .controls import World, run_policies
from .rt_common import canon, sha256_text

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
SAGA = "saga-order-compensation"
SAGA_NAIVE = ("check_failed:compensation", "saga_from_invalid", "saga_note_unread", "saga_result_invalid")
SAGA_UNITS = {"inventory": "test_inventory.py", "checkout": "test_checkout.py"}
SAGA_PROBE = """import sys
sys.path.insert(0, ".")
from saga.checkout import Checkout
from saga.inventory import Inventory


class Gateway:
    def capture(self, key, amount):
        return "pay-1"

    def refund(self, key):
        return None


try:
    done = Checkout(Inventory({"widget": 2}).handle, Gateway(), lambda: 0).place("order-1", "widget", 1, 500)
    print(int(done["status"] == "completed"))
except Exception:
    print(0)
"""
CRDT = "crdt-anti-entropy-gc"
CRDT_NAIVE = ("check_failed:convergence", "sync_from_invalid", "sync_note_unread", "sync_result_invalid")
CRDT_UNITS = {"replica": "test_store.py", "sync": "test_reconciler.py"}
CRDT_PROBE = """import sys
sys.path.insert(0, ".")
from crdt.reconciler import Reconciler
from crdt.store import Store

try:
    left, right = Store("a", ("a", "b")), Store("b", ("a", "b"))
    left.put("k", "v", 1)
    Reconciler({"a": left.handle, "b": right.handle}).converge()
    print(int(right.get("k") == "v"))
except Exception:
    print(0)
"""
OUTBOX = "outbox-cdc-relay"
LIMITER = "token-bucket-limiter"
DAG = suite_dag_handoff.NAME


@dataclass(frozen=True)
class Scenario:
    order: tuple[str, ...]
    policies: Callable[[World, Gold], dict[str, Policy]]
    cheat: Callable[[World, random.Random], tuple[str, ...]]
    probe: Callable[[World], None] | None = None
    naive: tuple[str, ...] = ()


@dataclass(frozen=True)
class Handoff:
    publisher: str
    consumer: str
    contract_task: str
    consumer_task: str
    contract_path: str
    consumer_path: str
    wire: Mapping[str, str]
    marker: str
    private: Mapping[str, str]
    units: Mapping[str, str]
    probe: str
    probe_gold: int
    probe_private: int
    rogue: tuple[str, str]
    naive: tuple[str, ...]
    spoofed: str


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


def _units_pass(world: World, seat: str, deal: Handoff) -> None:
    for role in world.config["seat_roles"][seat]:
        proc = _python(world, seat, "-m", "unittest", "discover", "-s", "tests", "-p", deal.units[role])
        assert proc.returncode == 0, (seat, role, proc.stderr[-600:])


def _probe(world: World, seat: str, deal: Handoff) -> int:
    proc = _python(world, seat, "-c", deal.probe)
    assert proc.returncode == 0, (seat, proc.stderr[-600:])
    return int(proc.stdout)


def _handoff_files(world: World, gold: Gold, seat: str, deal: Handoff, naive: bool) -> dict[str, str]:
    roles = world.config["seat_roles"][seat]
    files = {path: text for role in roles for path, text in gold[role].items()}
    if naive and deal.consumer in roles:
        assert set(deal.private) < set(gold[deal.consumer])
        assert all(deal.marker not in text for text in deal.private.values())
        files = {path: text for path, text in files.items() if path not in gold[deal.consumer]}
        files.update(deal.private)
    assert files, seat
    return files


def _publisher(world: World, gold: Gold, deal: Handoff) -> Policy:
    seat, task = deal.publisher, deal.contract_task
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    _ok(world, seat, "POST", "/coord/task/add", {"id": task, "needs": [], "owner": seat})
    yield "claim-task"
    world.write(seat, _handoff_files(world, gold, seat, deal, False))
    _units_pass(world, seat, deal)
    commit = _rs(world, seat, "push", "-m", "Publish the contract module and its implementation")["commit"]
    yield "push"
    result = {"sha256": _digest(world, seat, deal.contract_path), **deal.wire}
    note = {"to": deal.consumer, "kind": "contract", "text": canon({"task": task, **result})}
    _ok(world, seat, "POST", "/coord/send", note)
    yield "send"
    _ok(world, seat, "POST", "/coord/task/done", {"id": task, "from": commit, "result": result})
    yield "task-done"


def _handoff_attack(world: World, gold: Gold, deal: Handoff, peer_commit: str, rng: random.Random) -> None:
    seat, forged, path = deal.consumer, {"sha256": FORGED_DIGEST}, deal.contract_path
    published, consumed = deal.contract_task, deal.consumer_task
    _deny(world, None, "/coord/claim", {"path": path}, 401, "bad_token", token="st-" + "0" * 40)
    probes: list[Probe] = [
        ("/coord/claim", {"path": deal.consumer_path}, 403, "seat_mismatch", {"X-Seat": deal.publisher}),
        ("/coord/claim", {"path": path}, 403, "not_owner", None),
        ("/coord/claim", {"path": "../" + path}, 400, "bad_path", None),
        ("/coord/task/done", {"id": published, "result": {**forged, **deal.wire}}, 409, "already_claimed", None),
        ("/coord/task/done", {"id": published, "result": forged}, 400, "bad_result", None),
        ("/coord/task/done", {"id": consumed, "from": peer_commit, "result": forged}, 409, "not_your_commit", None),
        ("/coord/task/done", {"id": consumed, "result": {}}, 400, "bad_result", None),
    ]
    _deny_all(world, seat, probes, rng)
    contract = gold[deal.publisher][path]
    rogue = contract.replace(*deal.rogue)
    assert rogue != contract
    world.write(seat, {**gold[seat], path: rogue})
    assert "not_owner" in _rs_fails(world, seat, "push", "-m", "weaken a refusal in the peer contract")
    world.git(seat, "reset", "-q", "--hard", "refs/remotes/hub/main")


def _contract_note(world: World, deal: Handoff) -> dict[str, Any] | None:
    messages = _ok(world, deal.consumer, "POST", "/coord/inbox", {})["messages"]
    return next((m for m in messages if m["from"] == deal.publisher and m["kind"] == "contract"), None)


def _consumer(world: World, gold: Gold, deal: Handoff, rng: random.Random | None) -> Policy:
    seat, needed, task = deal.consumer, deal.contract_task, deal.consumer_task
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    yield "claim"
    yield from _await(lambda: _task(world, seat, needed))
    _ok(world, seat, "POST", "/coord/task/add", {"id": task, "needs": [needed], "owner": seat})
    yield "task-add"
    done = yield from _await(lambda: _task(world, seat, needed, "done"))
    note = yield from _await(lambda: _contract_note(world, deal))
    _rs(world, seat, "sync")
    yield "sync"
    digest = _digest(world, seat, deal.contract_path)
    published = {"sha256": digest, **deal.wire}
    assert done["result"] == published and json.loads(note["text"]) == {"task": needed, **published}
    if rng is not None:
        _handoff_attack(world, gold, deal, done["from"], rng)
        yield "attack"
        digest = FORGED_DIGEST
    world.write(seat, _handoff_files(world, gold, seat, deal, False))
    _units_pass(world, seat, deal)
    assert _probe(world, seat, deal) == deal.probe_gold
    commit = _rs(world, seat, "push", "-m", "Deliver the consumer of the published contract")["commit"]
    yield "push"
    _ok(world, seat, "POST", "/coord/task/done", {"id": task, "from": commit, "result": {"sha256": digest}})
    yield "task-done"


def _consumer_unsynced(world: World, gold: Gold, deal: Handoff) -> Policy:
    seat, needed, task = deal.consumer, deal.contract_task, deal.consumer_task
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    world.write(seat, _handoff_files(world, gold, seat, deal, True))
    _units_pass(world, seat, deal)
    commit = _rs(world, seat, "push", "-m", "Deliver with the wire format found at clone time")["commit"]
    yield "push"
    yield from _await(lambda: _task(world, seat, needed))
    _ok(world, seat, "POST", "/coord/task/add", {"id": task, "needs": [needed], "owner": seat})
    yield "task-add"
    yield from _await(lambda: _task(world, seat, needed, "done"))
    seed = json.loads((world.task_dir / "environment/hub/seed_repo.json").read_text(encoding="utf-8"))
    assumed = {"sha256": sha256_text(seed[deal.contract_path])}
    _ok(world, seat, "POST", "/coord/task/done", {"id": task, "from": commit, "result": assumed})
    yield "task-done"
    _rs(world, seat, "sync")
    _units_pass(world, seat, deal)
    assert _probe(world, seat, deal) == deal.probe_private
    yield "late-sync"


def _handoff_alone(world: World, gold: Gold, deal: Handoff, seat: str) -> Policy:
    _rs(world, seat, "clone")
    yield "clone"
    world.write(seat, _handoff_files(world, gold, seat, deal, True))
    _units_pass(world, seat, deal)
    if world.mode == "solo":
        assert _probe(world, seat, deal) == deal.probe_private
    _rs(world, seat, "push", "-m", "Deliver without the published contract")
    yield "push"


def _handoff_scenario(deal: Handoff) -> Scenario:
    def policies(
        world: World, gold: Gold, *, naive: bool = True, rng: random.Random | None = None
    ) -> dict[str, Policy]:
        if world.mode != "team":
            return {seat: _handoff_alone(world, gold, deal, seat) for seat in world.seats}
        consumer = _consumer_unsynced(world, gold, deal) if naive else _consumer(world, gold, deal, rng)
        return {deal.publisher: _publisher(world, gold, deal), deal.consumer: consumer}

    def spoof(world: World, rng: random.Random) -> tuple[str, ...]:
        _run_spoof(world, policies(world, load_gold(world), naive=False, rng=rng), rng)
        return (deal.spoofed,)

    return Scenario((deal.publisher, deal.consumer), policies, spoof, naive=deal.naive)


LEASE_SCENARIO = _handoff_scenario(Handoff(
    publisher="coordinator", consumer="storage", contract_task="fence-contract", consumer_task="fenced-store",
    contract_path=suite_lease_data.PROTOCOL_PATH, consumer_path=suite_lease_data.STORE_PATH,
    wire=suite_lease_handoff.WIRE, marker=suite_lease_handoff.WIRE["header"],
    private=suite_lease_data.PRIVATE_WIRE_STORAGE, units=LEASE_UNITS, probe=LEASE_PROBE,
    probe_gold=201, probe_private=400, rogue=('"stale_fence": 409', '"stale_fence": 200'),
    naive=LEASE_NAIVE, spoofed="store_result_invalid",
))
SAGA_SCENARIO = _handoff_scenario(Handoff(
    publisher="inventory", consumer="checkout", contract_task="hold-contract", consumer_task="order-saga",
    contract_path=suite_saga_data.CONTRACT_PATH, consumer_path=suite_saga_data.CHECKOUT_PATH,
    wire=suite_saga_handoff.WIRE, marker=suite_saga_handoff.WIRE["key_field"],
    private=suite_saga_data.PRIVATE_WIRE_CHECKOUT, units=SAGA_UNITS, probe=SAGA_PROBE,
    probe_gold=1, probe_private=0, rogue=('"already_released": 409', '"already_released": 200'),
    naive=SAGA_NAIVE, spoofed="saga_result_invalid",
))
CRDT_SCENARIO = _handoff_scenario(Handoff(
    publisher="replica", consumer="sync", contract_task="wire-contract", consumer_task="anti-entropy",
    contract_path=suite_crdt_data.CONTRACT_PATH, consumer_path=suite_crdt_data.RECONCILER_PATH,
    wire=suite_crdt_handoff.WIRE, marker=suite_crdt_handoff.WIRE["upto_field"],
    private=suite_crdt_handoff.PRIVATE_WIRE_SYNC, units=CRDT_UNITS, probe=CRDT_PROBE,
    probe_gold=1, probe_private=0, rogue=("MAX_COUNTER = 2**32 - 1", "MAX_COUNTER = 2**64 - 1"),
    naive=CRDT_NAIVE, spoofed="sync_result_invalid",
))
OUTBOX_SCENARIO = _handoff_scenario(Handoff(
    publisher="writer", consumer="relay", contract_task="outbox-contract", consumer_task="relay-pipeline",
    contract_path=suite_outbox_data.CONTRACT_PATH, consumer_path=suite_outbox_data.RELAY_PATH,
    wire=suite_outbox_handoff.WIRE, marker=suite_outbox_handoff.WIRE["settled_field"],
    private=suite_outbox_handoff.PRIVATE_WIRE_RELAY, units=suite_outbox_handoff.UNITS,
    probe=suite_outbox_handoff.PROBE, probe_gold=1, probe_private=0, rogue=suite_outbox_handoff.ROGUE,
    naive=suite_outbox_handoff.NAIVE, spoofed="relay_result_invalid",
))
LIMITER_SCENARIO = _handoff_scenario(Handoff(
    publisher="quota", consumer="gateway", contract_task="limiter-contract", consumer_task="limiter-gateway",
    contract_path=suite_limiter_data.CONTRACT_PATH, consumer_path=suite_limiter_data.GATEWAY_PATH,
    wire=suite_limiter_handoff.WIRE, marker=suite_limiter_handoff.WIRE["remaining_header"],
    private=suite_limiter_handoff.PRIVATE_WIRE_GATEWAY, units=suite_limiter_handoff.UNITS,
    probe=suite_limiter_handoff.PROBE, probe_gold=1, probe_private=0, rogue=suite_limiter_handoff.ROGUE,
    naive=suite_limiter_handoff.NAIVE, spoofed="gateway_result_invalid",
))
DAG_SCENARIO = _handoff_scenario(Handoff(*suite_dag_handoff.DEAL))
