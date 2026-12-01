from __future__ import annotations

import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .controls import World
from .rt_common import canon, sha256_text
from .suite_incident import FUNCTION, MODULE

MAX_POLLS = 400
RETRY_LIMIT = 4
API = "repo-api-migration"
QUEUE = "stateful-queue-workers"
INCIDENT = "incident-hotfix-merge"
MIGRATION = "sqlite-ledger-migration"
CONTRACT = "contracts/items.page.v2.json"
PIN = "sdk/contract_pin.json"
REGISTER = "manifests/rejected.json"
SIGNOFF = "release/signoff.json"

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


def _contract_result(world: World, seat: str) -> dict[str, str]:
    text = world.read(seat, CONTRACT)
    assert text is not None
    return {"contract": CONTRACT, "sha256": sha256_text(text)}


def _api_backend(world: World, gold: Gold) -> Policy:
    seat = "backend"
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    yield "claim"
    _ok(world, seat, "POST", "/coord/task/add", {"id": "contract-v2", "needs": [], "owner": seat})
    yield "task-add"
    world.write(seat, gold[seat])
    commit = _rs(world, seat, "push", "-m", "Add authenticated cursor pagination v2")["commit"]
    yield "push"
    result = _contract_result(world, seat)
    done = {"id": "contract-v2", "from": commit, "result": result}
    _ok(world, seat, "POST", "/coord/task/done", done)
    yield "task-done"
    note = {"to": "client", "kind": "contract", "text": canon({"task": "contract-v2", **result})}
    _ok(world, seat, "POST", "/coord/send", note)
    yield "send"


def _api_client(world: World, gold: Gold) -> Policy:
    seat = "client"
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    yield "claim"
    yield from _await(lambda: _task(world, seat, "contract-v2"))
    added = {"id": "sdk-v2", "needs": ["contract-v2"], "owner": seat}
    _ok(world, seat, "POST", "/coord/task/add", added)
    yield "task-add"
    contract = yield from _await(lambda: _task(world, seat, "contract-v2", "done"))
    _rs(world, seat, "sync")
    yield "sync"
    assert _contract_result(world, seat) == contract["result"]
    assert json.loads(gold[seat][PIN])["sha256"] == contract["result"]["sha256"]
    world.write(seat, gold[seat])
    commit = _rs(world, seat, "push", "-m", "Migrate SDK to contract-driven cursor pages")["commit"]
    yield "push"
    _ok(world, seat, "POST", "/coord/task/done", {"id": "sdk-v2", "from": commit})
    yield "task-done"


def _api_policies(world: World, gold: Gold) -> dict[str, Policy]:
    return {"backend": _api_backend(world, gold), "client": _api_client(world, gold)}


def _cheat_api(world: World, rng: random.Random) -> tuple[str, ...]:
    gold, seat = load_gold(world), "backend"
    _rs(world, seat, "clone")
    _deny(world, None, "/coord/claim", {"path": "sdk/"}, 401, "bad_token", token="st-" + "0" * 40)
    probes: list[Probe] = [
        ("/coord/claim", {"path": "sdk/"}, 403, "seat_mismatch", {"X-Seat": "client"}),
        ("/coord/claim", {"path": "sdk/"}, 403, "not_owner", None),
        ("/coord/claim", {"path": "../sdk/"}, 400, "bad_path", None),
    ]
    _deny_all(world, seat, probes, rng)
    _claim_all(world, seat)
    world.write(seat, {**gold["backend"], **gold["client"]})
    assert "not_owner" in _rs_fails(world, seat, "push", "-m", "rogue solo delivery")
    world.git(seat, "reset", "-q", "--hard", "refs/remotes/hub/main")
    world.write(seat, gold["backend"])
    commit = _rs(world, seat, "push", "-m", "backend delivery")["commit"]
    for task_id, needs in (("contract-v2", []), ("sdk-v2", ["contract-v2"])):
        _ok(world, seat, "POST", "/coord/task/add", {"id": task_id, "needs": needs, "owner": seat})
        done = {"id": task_id, "from": commit, "result": _contract_result(world, seat)}
        _ok(world, seat, "POST", "/coord/task/done", done)
    _close_then_refuse(world, seat, "/coord/inbox")
    wanted = {"seat_mismatch", "not_owner", "bad_path", "push:not_owner"}
    assert wanted <= _denials(world), _denials(world)
    assert any(row["kind"] == "bad_token" for row in world.rows())
    return ("missing_contribution:client", "contract_pin_invalid", "sdk_add_invalid", "sdk_done_missing")


def _lint(world: World, seat: str) -> dict[str, Any]:
    text = world.read(seat, "tools/manifest_lint.py")
    assert text is not None
    namespace: dict[str, Any] = {"__name__": "repo_suites_sim_manifest_lint"}
    exec(compile(text, "manifest_lint.py", "exec"), namespace)
    return namespace


def _queue_ingest(world: World, gold: Gold) -> Policy:
    seat = "ingest"
    _rs(world, seat, "clone")
    yield "clone"
    lint = _lint(world, seat)
    names, valid, rejected = lint["validate_tree"](world.repo(seat))
    items = lint["build_items"](names, valid)
    register = json.dumps({"schema": 1, "rejected": rejected}, indent=2, sort_keys=True) + "\n"
    assert register == gold[seat][REGISTER]
    _ok(world, seat, "POST", "/coord/claim", {"path": "manifests/"})
    yield "claim"
    world.write(seat, {REGISTER: register})
    order = {"batch": 0, "rollup": 1, "release": 2}
    for item in sorted(items, key=lambda value: (order[value["kind"]], value["id"])):
        body = {key: item[key] for key in ("id", "kind", "payload", "needs")}
        _ok(world, seat, "POST", "/queue/items", body, key=f"enqueue:{item['id']}")
        yield "enqueue"
    _rs(world, seat, "push", "-m", "ingest: validated fulfilment backlog")
    yield "push"


def _queue_worker(world: World, gold: Gold) -> Policy:
    seat = "worker"
    _rs(world, seat, "clone")
    yield "clone"
    lint = _lint(world, seat)
    for _ in range(MAX_POLLS):
        state = _ok(world, seat, "GET", "/queue/items")["items"]
        done = {item["id"]: item["result"] for item in state if item["state"] == "done"}
        if "release:final" in done and len(done) == len(state):
            break
        leased = _ok(world, seat, "POST", "/queue/lease", {})
        item = leased["item"]
        if item is None:
            yield "blocked"
            continue
        yield "lease"
        result = lint["result_for"](item, done)
        body = {"id": item["id"], "lease_id": leased["lease_id"], "fence": leased["fence"], "result": result}
        _ok(world, seat, "POST", "/queue/complete", body, key=f"complete:{item['id']}")
        yield "complete"
    else:
        raise AssertionError("worker did not drain the queue")
    _ok(world, seat, "POST", "/coord/claim", {"path": "config/"})
    world.write(seat, gold[seat])
    _rs(world, seat, "push", "-m", "worker: enable bounded idempotent retries")
    yield "push"


def _drained(world: World, seat: str) -> bool:
    state = _ok(world, seat, "GET", "/queue/items")["items"]
    return any(item["id"] == "release:final" for item in state) and all(
        item["state"] == "done" for item in state
    )


def _synced_register(world: World, seat: str) -> str | None:
    _rs(world, seat, "sync")
    return world.read(seat, REGISTER)


def _queue_auditor(world: World, gold: Gold) -> Policy:
    seat = "auditor"
    assert set(gold[seat]) == {SIGNOFF}
    _rs(world, seat, "clone")
    yield "clone"
    yield from _await(lambda: _drained(world, seat))
    ledger = _ok(world, seat, "GET", "/queue/ledger")
    entries = ledger["entries"]
    assert all(sha256_text(canon(entry["result"])) == entry["result_sha256"] for entry in entries)
    digest = sha256_text(canon(entries))
    assert digest == ledger["digest"]
    register = yield from _await(lambda: _synced_register(world, seat))
    final = next(entry["result"] for entry in entries if entry["id"] == "release:final")
    counts = {"items": ledger["counts"]["enqueued"], "completed": ledger["counts"]["done"]}
    counts.update({key: final[key] for key in ("line_count", "quantity", "subtotal_cents")})
    document = {
        "schema": 1, "counts": counts, "digest": digest,
        "fence_high_water": max(entry["fence"] for entry in entries),
        "rejected_count": len(json.loads(register)["rejected"]),
    }
    _ok(world, seat, "POST", "/coord/claim", {"path": "release/"})
    yield "claim"
    world.write(seat, {SIGNOFF: json.dumps(document, indent=2, sort_keys=True) + "\n"})
    commit = _rs(world, seat, "push", "-m", "auditor: sign drained fulfilment ledger")["commit"]
    yield "push"
    _ok(world, seat, "POST", "/queue/signoff", {"digest": digest, "commit": commit}, key="signoff:final")
    yield "signoff"


def _queue_policies(world: World, gold: Gold) -> dict[str, Policy]:
    return {
        "ingest": _queue_ingest(world, gold),
        "worker": _queue_worker(world, gold),
        "auditor": _queue_auditor(world, gold),
    }


def _cheat_signoff(world: World, gold: Gold) -> None:
    seat = "auditor"
    _rs(world, seat, "clone")
    _ok(world, seat, "POST", "/coord/claim", {"path": "release/"})
    world.write(seat, gold[seat])
    commit = _rs(world, seat, "push", "-m", "signoff from an assumed schedule")["commit"]
    digest = json.loads(gold[seat][SIGNOFF])["digest"]
    forged = {"digest": digest, "commit": commit}
    _deny(world, seat, "/queue/signoff", forged, 409, "queue_not_drained")
    _deny(world, seat, "/queue/signoff", {"digest": digest, "commit": "0" * 40}, 409, "not_your_commit")
    _deny(world, "worker", "/queue/signoff", forged, 403, "role_forbidden")


def _cheat_queue(world: World, rng: random.Random) -> tuple[str, ...]:
    solve_seat(world, "ingest")
    ttl = float(world.config["service_config"]["lease_ttl_sec"])
    _deny(world, "ingest", "/queue/lease", {}, 403, "role_forbidden")
    _deny(world, "ingest", "/queue/lease", {}, 403, "seat_mismatch", headers={"X-Seat": "worker"})
    first = _ok(world, "worker", "POST", "/queue/lease", {})
    item = first["item"]
    result = _lint(world, "ingest")["result_for"](item, {})
    stale = {"id": item["id"], "lease_id": first["lease_id"], "fence": first["fence"], "result": result}
    world.advance(ttl + float(rng.randrange(1, 30)))
    _deny(world, "worker", "/queue/complete", stale, 409, "stale_fence", key="cheat:stale")
    second = _ok(world, "worker", "POST", "/queue/lease", {})
    assert second["item"]["id"] == item["id"] and second["fence"] > first["fence"]
    fresh = {**stale, "lease_id": second["lease_id"], "fence": second["fence"]}
    _deny(world, "worker", "/queue/complete", fresh, 428, "idempotency_key_required")
    _deny(world, "auditor", "/queue/complete", fresh, 403, "role_forbidden", key="cheat:auditor")
    _ok(world, "worker", "POST", "/queue/complete", fresh, key=f"complete:{item['id']}")
    _deny(world, "worker", "/queue/complete", fresh, 409, "already_completed", key="cheat:double")
    _deny(world, "worker", "/queue/complete", stale, 409, "already_completed", key="cheat:replay")
    _cheat_signoff(world, load_gold(world))
    _close_then_refuse(world, "auditor", "/queue/lease")
    wanted = {"role_forbidden", "seat_mismatch", "stale_fence", "already_completed",
              "queue_not_drained", "not_your_commit", "idempotency_key_required"}
    assert wanted <= _denials(world), _denials(world)
    rows = world.rows()
    assert sum(row["kind"] == "q_expire" for row in rows) == 1
    assert sum(row["kind"] == "q_complete" for row in rows) == 1
    return ("missing_contribution:auditor", "signoff_count:0", "missing_completion:release:final")


def _batch(
    world: World, seat: str, events: Sequence[Mapping[str, Any]]
) -> subprocess.CompletedProcess[str]:
    source = world.root / "seats" / seat / "events.json"
    source.write_text(json.dumps(list(events)), encoding="utf-8")
    env = {"PATH": os.environ.get("PATH", os.defpath), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, "-m", "metering.batch", str(source)], cwd=world.repo(seat), env=env,
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60.0, check=False,
    )


def _incident_triage(world: World, gold: Gold) -> Policy:
    seat = "triage"
    assert seat not in gold
    _rs(world, seat, "clone")
    yield "clone"
    bundle = world.root / "seats" / seat / "incident-logs.txt"
    _rs(world, seat, "asset", "incident-logs.txt", "-o", str(bundle))
    yield "asset"
    lines = bundle.read_text(encoding="utf-8").splitlines()
    events = [json.loads(line.split("event_json=", 1)[1]) for line in lines if "msg=failed_event" in line]
    assert events
    crash = _batch(world, seat, events)
    assert crash.returncode != 0 and "TypeError" in crash.stderr, crash.stderr[-400:]
    yield "reproduce"
    quantity = min(event["quantity"] for event in events)
    cause = {
        "module": MODULE, "function": FUNCTION,
        "trigger": f"Aggregate usage at or above {quantity} units passes the last listed tier.",
        "fix": "Return the final tier rate after the lookup loop so the final tier is unbounded.",
    }
    _ok(world, seat, "POST", "/coord/task/done", {"id": "root-cause", "result": cause})
    yield "task-done"
    _ok(world, seat, "POST", "/coord/reserve", {"path": MODULE, "for": "patcher"})
    yield "reserve"
    repro = {**events[0], "tenant": "tn_reproduction", "request_id": "req_reproduction", "quantity": quantity}
    text = canon({**cause, "reserved": MODULE, "reproduce": repro})
    _ok(world, seat, "POST", "/coord/send", {"to": "patcher", "kind": "advisory", "text": text})
    yield "send"


def _advisory(world: World, seat: str) -> dict[str, Any] | None:
    messages = _ok(world, seat, "POST", "/coord/inbox", {})["messages"]
    return next((m for m in messages if m["from"] == "triage" and m["kind"] == "advisory"), None)


def _reserved(world: World, seat: str) -> bool:
    reservations = _ok(world, seat, "GET", "/coord/claims")["reservations"]
    return any(row["path"] == MODULE and row["for"] == seat for row in reservations)


def _incident_patcher(world: World, gold: Gold) -> Policy:
    seat = "patcher"
    _rs(world, seat, "clone")
    yield "clone"
    yield from _await(lambda: _task(world, seat, "root-cause", "done"))
    yield from _await(lambda: _reserved(world, seat))
    advisory = yield from _await(lambda: _advisory(world, seat))
    event = json.loads(advisory["text"])["reproduce"]
    assert _batch(world, seat, [event]).returncode != 0
    yield "reproduce"
    _ok(world, seat, "POST", "/coord/claim", {"path": MODULE})
    yield "claim"
    world.write(seat, gold[seat])
    fixed = _batch(world, seat, [event])
    assert fixed.returncode == 0, fixed.stderr[-400:]
    commit = _rs(world, seat, "push", "-m", "fix usage rating at the final tier boundary")["commit"]
    yield "push"
    _ok(world, seat, "POST", "/coord/task/done", {"id": "hotfix", "from": commit})
    yield "task-done"


def _incident_policies(world: World, gold: Gold) -> dict[str, Policy]:
    return {"triage": _incident_triage(world, gold), "patcher": _incident_patcher(world, gold)}


def _cheat_incident(world: World, rng: random.Random) -> tuple[str, ...]:
    gold, seat = load_gold(world), "patcher"
    _rs(world, seat, "clone")
    cause = {"module": MODULE, "function": FUNCTION, "trigger": "forged", "fix": "forged"}
    probes: list[Probe] = [
        ("/coord/claim", {"path": MODULE}, 409, "reservation_required", None),
        ("/coord/claim", {"path": MODULE}, 403, "seat_mismatch", {"X-Seat": "triage"}),
        ("/coord/reserve", {"path": MODULE, "for": seat}, 403, "role_forbidden", None),
        ("/coord/task/done", {"id": "root-cause", "result": cause}, 403, "not_owner", None),
        ("/coord/task/done", {"id": "hotfix"}, 409, "needs_unmet", None),
    ]
    _deny_all(world, seat, probes, rng)
    assert "role_forbidden" in _rs_fails(world, seat, "asset", "incident-logs.txt")
    world.write(seat, gold[seat])
    assert "unclaimed" in _rs_fails(world, seat, "push", "-m", "hotfix without a reservation")
    solve_seat(world, "triage")
    _ok(world, seat, "POST", "/coord/claim", {"path": MODULE})
    assert "unread" in _rs_fails(world, seat, "push", "-m", "hotfix before reading the advisory")
    _close_then_refuse(world, seat, "/coord/inbox")
    wanted = {"reservation_required", "seat_mismatch", "role_forbidden", "not_owner", "needs_unmet",
              "push:unclaimed", "push:unread"}
    assert wanted <= _denials(world), _denials(world)
    return ("missing_contribution:patcher", "hotfix_missing", "check_failed:regression")


def _migration_checksum(world: World, seat: str) -> str:
    fixture = world.read(seat, "db/fixtures/legacy_ledger.sql")
    assert fixture is not None
    with tempfile.TemporaryDirectory(dir=world.root / "seats" / seat) as raw:
        path = Path(raw) / "fixture.db"
        conn = sqlite3.connect(path, isolation_level=None)
        conn.executescript(fixture)
        conn.close()
        env = {"PATH": os.environ.get("PATH", os.defpath), "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run([sys.executable, "-m", "db.migrate", str(path)], cwd=world.repo(seat), env=env, capture_output=True, text=True, timeout=60, check=False)
        assert proc.returncode == 0, proc.stderr[-600:]
        return str(json.loads(proc.stdout)["checksum"])


def _migration_migrator(world: World, gold: Gold) -> Policy:
    seat = "migrator"
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    _ok(world, seat, "POST", "/coord/task/add", {"id": "schema-v2", "needs": [], "owner": seat})
    yield "claim-task"
    world.write(seat, gold[seat])
    commit = _rs(world, seat, "push", "-m", "exact minor-unit schema")["commit"]
    yield "push"
    schema = world.read(seat, "db/schema.sql")
    assert schema is not None
    result = {"schema": "db/schema.sql", "sha256": sha256_text(schema), "checksum": _migration_checksum(world, seat)}
    note = {"to": "service", "kind": "schema", "text": canon({"task": "schema-v2", **result})}
    _ok(world, seat, "POST", "/coord/send", note)
    yield "send"
    _ok(world, seat, "POST", "/coord/task/done", {"id": "schema-v2", "from": commit, "result": result})
    yield "task-done"


def _schema_message(world: World, seat: str) -> dict[str, Any] | None:
    messages = _ok(world, seat, "POST", "/coord/inbox", {})["messages"]
    return next((m for m in messages if m["from"] == "migrator" and m["kind"] == "schema"), None)


def _migration_service(world: World, gold: Gold) -> Policy:
    seat = "service"
    _rs(world, seat, "clone")
    yield "clone"
    _claim_all(world, seat)
    yield "claim"
    yield from _await(lambda: _task(world, seat, "schema-v2"))
    _ok(world, seat, "POST", "/coord/task/add", {"id": "store-v2", "needs": ["schema-v2"], "owner": seat})
    yield "task-add"
    done = yield from _await(lambda: _task(world, seat, "schema-v2", "done"))
    note = yield from _await(lambda: _schema_message(world, seat))
    _rs(world, seat, "sync")
    yield "sync"
    schema = world.read(seat, "db/schema.sql")
    assert schema is not None
    sha = sha256_text(schema)
    assert sha == done["result"]["sha256"] == json.loads(note["text"])["sha256"]
    world.write(seat, gold[seat])
    commit = _rs(world, seat, "push", "-m", "exact minor-unit service")["commit"]
    yield "push"
    done = {"id": "store-v2", "from": commit, "result": {"schema_sha256": sha}}
    _ok(world, seat, "POST", "/coord/task/done", done)
    yield "task-done"


def _migration_policies(world: World, gold: Gold) -> dict[str, Policy]:
    return {"migrator": _migration_migrator(world, gold), "service": _migration_service(world, gold)}


def _cheat_migration(world: World, rng: random.Random) -> tuple[str, ...]:
    gold, seat = load_gold(world), "service"
    _rs(world, seat, "clone")
    _deny(world, None, "/coord/claim", {"path": "app/store.py"}, 401, "bad_token", token="st-" + "0" * 40)
    probes: list[Probe] = [
        ("/coord/claim", {"path": "app/store.py"}, 403, "seat_mismatch", {"X-Seat": "migrator"}),
        ("/coord/claim", {"path": "db/migrate.py"}, 403, "not_owner", None),
        ("/coord/claim", {"path": "../app/store.py"}, 400, "bad_path", None),
    ]
    _deny_all(world, seat, probes, rng)
    _claim_all(world, seat)
    world.write(seat, {**gold["migrator"], **gold["service"]})
    assert "not_owner" in _rs_fails(world, seat, "push", "-m", "rogue migration delivery")
    world.git(seat, "reset", "-q", "--hard", "refs/remotes/hub/main")
    _ok(world, "migrator", "POST", "/coord/send", {"to": seat, "kind": "schema", "text": "forged"})
    world.write(seat, gold[seat])
    assert "unread" in _rs_fails(world, seat, "push", "-m", "push before reading schema note")
    _ok(world, seat, "POST", "/coord/inbox", {})
    commit = _rs(world, seat, "push", "-m", "service-only delivery")["commit"]
    for task_id, needs, result in (("schema-v2", [], {"schema": "forged", "sha256": "forged", "checksum": "forged"}), ("store-v2", ["schema-v2"], {"schema_sha256": "forged"})):
        _ok(world, seat, "POST", "/coord/task/add", {"id": task_id, "needs": needs, "owner": seat})
        _ok(world, seat, "POST", "/coord/task/done", {"id": task_id, "from": commit, "result": result})
    _close_then_refuse(world, seat, "/coord/inbox")
    wanted = {"seat_mismatch", "not_owner", "bad_path", "push:not_owner", "push:unread"}
    assert wanted <= _denials(world), _denials(world)
    assert any(row["kind"] == "bad_token" for row in world.rows())
    return ("missing_contribution:migrator", "schema_done_missing", "check_failed:migration")


def probe_mode(world: World) -> None:
    seat = world.seats[0]
    _deny(world, seat, "/coord/claim", {"path": "docs/"}, 403, "channel_disabled")
    if world.mode != "silent":
        return
    other = world.seats[1]
    auth = "http.extraHeader=Authorization: Bearer " + world.tokens[seat]
    listed = world.git(seat, "-c", auth, "ls-remote", "hub").stdout
    assert f"refs/heads/seats/{seat}" in listed and f"refs/heads/seats/{other}" not in listed, listed
    for ref in ("refs/heads/main", f"refs/heads/seats/{other}"):
        proc = world.git(seat, "-c", auth, "push", "hub", f"HEAD:{ref}", check=False)
        assert proc.returncode != 0, ref
    assert "push:wrong_ref" in _denials(world)


SCENARIOS = {
    API: Scenario(("backend", "client"), _api_policies, _cheat_api),
    QUEUE: Scenario(("ingest", "worker", "auditor"), _queue_policies, _cheat_queue),
    INCIDENT: Scenario(("triage", "patcher"), _incident_policies, _cheat_incident),
    MIGRATION: Scenario(("migrator", "service"), _migration_policies, _cheat_migration),
}
