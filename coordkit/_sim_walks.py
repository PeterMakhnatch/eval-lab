from __future__ import annotations

import hashlib
import json
import math
import random
import re
from collections import Counter
from collections.abc import Callable
from fractions import Fraction
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import claims
from ._sim_faults import SEATS, Scenario, SimRun, make_world
from .codec import parse_events_jsonl
from .deadlock import find_cycles
from .idempotency import IDEMPOTENCY_HEADER
from .rfc4299 import export_system_snapshot
from .server import CoordConfig, CoordWorld
from .shakeout import VirtualClock
from .tasks import STATES, TTL_DEFAULT_SEC, TTL_MAX_SEC, TTL_MIN_SEC

LOG_EVERY, MICRO, EPS, IDEM_CAP = 20, 1_000_000, 1e-6, 4
QUIET = CoordConfig(rate_capacity=0)
CLAIM_SEATS = tuple(f"c{index}" for index in range(10))
TASK_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
SPEC_FIELDS = frozenset(("id", "title", "needs", "max_attempts"))
TASK_KEYS = ("id", "creator", "needs", "state", "attempts", "max_attempts", "holder", "lease_id", "expires_at", "result", "failed_reason")
TASK_CHECKS = ("task_state_known", "task_transition_legal", "task_ready_needs_completed", "task_waiting_needs_open", "task_failed_need_gates", "task_one_live_lease", "task_expiry_requeues")
CLAIMABLE, LIVE_STATES = ("ready", "released"), ("ready", "claimed", "released", "completed")
LEGAL = frozenset((("waiting", "ready"), ("waiting", "failed"), ("ready", "claimed"), ("released", "claimed"), ("claimed", "completed"), ("claimed", "failed"), ("claimed", "released"), ("claimed", "ready")))
TTL_GOOD, TTL_BAD, JUNK_LEASES = (None, None, 30, 45.5, 12, 200, 5, 10**9), (0, -3, "x", True), (1, "x", True, 10**6, None)
BATCH_FAULTS = ("ok",) * 8 + ("cycle", "cycle", "unknown", "dup_need", "over_needs", "bad_need", "bad_key", "attempts", "exists", "dup_id", "empty")
FAULT_NEEDS = {"unknown": ["ghost"], "dup_need": ["d0", "d0"], "over_needs": [f"x{index}" for index in range(33)], "bad_need": ["bad id"]}
HOSTILE: tuple[tuple[Any, str], ...] = tuple((raw, "invalid_prefix") for raw in ("", "/abs", "../x", "a/../b", "./a", "a/./b", "a\\b", "c:x", "q" * 300, "a//b", 7, None, ".", "/", "   ")) + (("a\x00b", "unsafe_json_value"),)
GOOD_KEYS, BAD_KEYS = tuple(f"key-{index}" for index in range(6)), ("bad key", "", "x" * 129, ["a", "b"])
Outcome = tuple[str | None, int, dict[str, Any], Any, str]


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


class _Ctx:
    def __init__(self, run: SimRun, root: Path, name: str, *, file: str = "", seats: tuple[str, ...] = SEATS, config: CoordConfig = QUIET, waiter: bool = False) -> None:
        self.run, self.name, self.clock, self.waits, self.statuses = run, name, VirtualClock(), list[float](), list[int]()
        self.world = make_world(root, file or name, self.clock, self._wait if waiter else None, seats=seats, config=config)

    def _wait(self, deadline: float) -> None:
        assert deadline >= self.clock.now
        self.waits.append(round(deadline - self.clock.now, 6))
        self.clock.set(deadline)

    def req(self, phase: str, seat: str, method: str, path: str, body: Any = None, key: Any = None) -> tuple[int, dict[str, Any]]:
        status, out = self.world.dispatch(seat, method, path, body, headers=None if key is None else {IDEMPOTENCY_HEADER: key})
        self.statuses.append(status)
        self.run.require(f"{self.name}.{phase}", "no_server_error", status not in (500, 507), f"{method} {path} status={status} error={out.get('error')}")
        if len(self.statuses) % LOG_EVERY == 0:
            self.check_log(f"{self.name}.{phase}")
        return status, out

    def check_log(self, step: str) -> list[dict[str, Any]]:
        world, data = self.world, self.world.events_path.read_bytes() if self.world.events_path is not None else b""
        try:
            events, error = parse_events_jsonl(data), ""
        except ValueError as exc:
            events, error = [], str(exc)
        self.run.require(step, "wal_chain_verifies", not error, error)
        self.run.require(step, "wal_length_matches_seq", len(events) == world.seq, f"events={len(events)} seq={world.seq}")
        self.run.require(step, "wal_bytes_match_size", world.log_bytes == len(data) and world.log_intact, f"log_bytes={world.log_bytes} file={len(data)}")
        return events

    def finish(self) -> None:
        self.check_log(self.name)
        expected = hashlib.sha256(_json_bytes(self.world.state_snapshot())).hexdigest()
        digest = self.world.state_digest()
        self.run.require(self.name, "snapshot_sha256_matches", digest == expected, f"got={digest} expected={expected}")
        self.run.note({"scenario": self.name, "statuses": self.statuses, "digest": digest})


def _ask(rng: random.Random) -> Any:
    return rng.choice(TTL_BAD if rng.random() < 0.15 else TTL_GOOD)


def _ttl(raw: Any, lo: float, hi: float) -> float | None:
    return float(TTL_DEFAULT_SEC) if raw is None else None if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0 else round(min(float(hi), max(float(lo), float(raw))), 6)


def _kahn(graph: dict[str, list[str]]) -> list[str] | None:
    indegree, children = {node: len(needs) for node, needs in graph.items()}, {node: list[str]() for node in graph}
    for node, needs in graph.items():
        for need in needs:
            children[need].append(node)
    order = [node for node, degree in indegree.items() if degree == 0]
    for head in range(len(graph)):
        for child in children[order[head]] if head < len(order) else ():
            indegree[child] -= 1
            order += [child] if indegree[child] == 0 else []
    return order if len(order) == len(graph) else None


def _overlap(left: str, right: str) -> bool:
    return left.startswith(right) or right.startswith(left)


def _pick(view: Any) -> dict[str, Any] | None:
    return {key: view.get(key) for key in TASK_KEYS} if isinstance(view, dict) else None


def _monotonic(run: SimRun, step: str, name: str, memo: dict[str, Any], leases: list[int]) -> None:
    fresh = [lease for lease in leases if lease not in memo["seen"]]
    run.require(step, name, all(lease > memo["max"] for lease in fresh) and len(fresh) <= 1, f"fresh={fresh} max={memo['max']}")
    memo["seen"].update(fresh)
    memo["max"] = max([memo["max"], *fresh])


def _walk(ctx: _Ctx, rng: random.Random, count: int, weights: dict[str, int], table: str, act: Callable[[str], Outcome], verify: Callable[[str, str, Outcome, Any], None]) -> None:
    for _ in range(count):
        phase = rng.choices(tuple(weights), weights=tuple(weights.values()))[0]
        step, before = f"{ctx.name}.{phase}", getattr(ctx.world, table).snapshot()
        outcome = act(phase)
        err, status, out, _, label = outcome
        ok = status == 200 if err is None else (status != 200 and out.get("error") == err)
        ctx.run.require(step, label if err is None else f"refused_{err}", ok, f"expected={err} status={status} error={out.get('error')}")
        snap = ctx.world.state_snapshot()[table]
        if err is not None:
            ctx.run.require(step, "refused_op_changes_nothing", before == snap)
        verify(step, phase, outcome, snap)
    ctx.finish()


class _TaskModel:
    def __init__(self) -> None:
        self.tasks, self.dead, self.next_lease, self.made = dict[str, dict[str, Any]](), dict[int, str](), 1, 0

    def _clear(self, task: dict[str, Any], state: str) -> None:
        if task["lease_id"] is not None:
            self.dead[task["lease_id"]] = task["id"]
        task.update(state=state, holder=None, lease_id=None, expires_at=None)

    def _fail(self, root: str, reason: str) -> None:
        self._clear(self.tasks[root], "failed")
        self.tasks[root]["failed_reason"], queue = reason, [root]
        for head in range(len(self.tasks)):
            for dep in self.tasks.values() if head < len(queue) else ():
                if queue[head] in dep["needs"] and dep["state"] == "waiting":
                    dep.update(state="failed", failed_reason="dependency_failed")
                    queue.append(dep["id"])

    def expire(self, now: float) -> None:
        for task in [task for task in self.tasks.values() if task["state"] == "claimed" and task["expires_at"] <= now]:
            task["attempts"] += 1
            self._clear(task, "ready")
            if task["attempts"] >= task["max_attempts"]:
                self._fail(task["id"], "attempts_exhausted")

    def batch_error(self, specs: list[dict[str, Any]]) -> str | None:
        ids = [spec["id"] for spec in specs]
        bad = any(set(spec) - SPEC_FIELDS or len(spec["needs"]) > 32 or len(set(spec["needs"])) != len(spec["needs"]) or not all(TASK_ID.fullmatch(need) for need in spec["needs"]) or not 1 <= spec.get("max_attempts", 3) <= 16 for spec in specs)
        unknown = any(need not in self.tasks and need not in ids for spec in specs for need in spec["needs"])
        return ("invalid_batch" if not 1 <= len(specs) <= 64 else "invalid_task_spec" if bad else "task_exists" if len(set(ids)) != len(ids) or any(tid in self.tasks for tid in ids)
                else "unknown_need" if unknown else "needs_cycle" if _kahn({spec["id"]: [need for need in spec["needs"] if need in ids] for spec in specs}) is None else None)

    def add(self, seat: str, specs: list[dict[str, Any]]) -> None:
        byid = {spec["id"]: spec for spec in specs}
        order = _kahn({tid: [need for need in spec["needs"] if need in byid] for tid, spec in byid.items()})
        assert order is not None
        for tid, spec in byid.items():
            self.tasks[tid] = {"id": tid, "creator": seat, "needs": list(spec["needs"]), "state": "waiting", "attempts": 0, "max_attempts": spec.get("max_attempts", 3), "holder": None, "lease_id": None, "expires_at": None, "result": None, "failed_reason": None}
        for tid in order:
            seen = [self.tasks[need]["state"] for need in byid[tid]["needs"]]
            self.tasks[tid].update(state="failed" if "failed" in seen else "ready" if all(state == "completed" for state in seen) else "waiting", failed_reason="dependency_failed" if "failed" in seen else None)

    def claim(self, seat: str, tid: str | None, ask: Any, actors: Any, now: float) -> tuple[str | None, str | None]:
        valid = isinstance(actors, list) and 1 <= len(actors) <= 16 and all(isinstance(actor, str) and actor in SEATS for actor in actors) and len(set(actors)) == len(actors)
        trusted, ttl = {seat} if actors is None else set(actors) if valid else None, _ttl(ask, TTL_MIN_SEC, TTL_MAX_SEC)
        if tid is None and trusted is not None:
            tid = next((key for key, task in self.tasks.items() if task["state"] in CLAIMABLE and task["creator"] in trusted), "")
        task = self.tasks.get(tid or "")
        err = ("invalid_from_actors" if trusted is None else "invalid_ttl" if ttl is None else None if tid == "" else "unknown_task" if task is None
               else "untrusted_creator" if task["creator"] not in trusted else "task_not_claimable" if task["state"] not in CLAIMABLE else None)
        if err is not None or task is None or ttl is None:
            return err, None
        task.update(state="claimed", holder=seat, lease_id=self.next_lease, expires_at=round(now + ttl, 6))
        self.next_lease += 1
        return None, tid

    def fence(self, op: str, seat: str, tid: str, lease: Any, extra: Any, now: float) -> str | None:
        task, ttl = self.tasks.get(tid), _ttl(extra, TTL_MIN_SEC, TTL_MAX_SEC)
        err = ("unknown_task" if task is None else "invalid_lease_id" if isinstance(lease, bool) or not isinstance(lease, int) else "stale_lease_fence" if task["state"] != "claimed" or task["lease_id"] != lease
               else "lease_not_owned" if task["holder"] != seat else "invalid_ttl" if op == "renew" and ttl is None else None)
        if err is not None or task is None:
            return err
        if op == "renew":
            task["expires_at"] = round(now + (ttl or 0.0), 6)
        elif op == "fail":
            self._fail(tid, extra or "failed")
        else:
            self._clear(task, "completed" if op == "complete" else "released")
            task["result"] = extra if op == "complete" else None
            for dep in self.tasks.values():
                if tid in dep["needs"] and dep["state"] == "waiting" and all(self.tasks[need]["state"] == "completed" for need in dep["needs"]):
                    dep["state"] = "ready"
        return None


def _task_act(ctx: _Ctx, model: _TaskModel, rng: random.Random, phase: str) -> Outcome:
    seat, ask, now, roll = rng.choice(SEATS), _ask(rng), ctx.clock.now, rng.random()
    if phase == "add":
        size, pool, fault = rng.randint(1, 4), list(model.tasks), rng.choice(BATCH_FAULTS)
        ids, model.made = [f"t{model.made + offset}" for offset in range(size)], model.made + size
        needs = [rng.sample(pool + ids[:index], min(len(pool) + index, rng.randint(0, 2))) for index in range(size)]
        span = rng.randint(1, size) if fault == "cycle" else 0
        for index in range(span):
            needs[index] = needs[index] if ids[(index + 1) % span] in needs[index] else [*needs[index], ids[(index + 1) % span]]
        needs[0] = needs[0] + FAULT_NEEDS.get(fault, [])
        specs: list[dict[str, Any]] = [{"id": ids[index], "title": f"task {ids[index]}", "needs": needs[index]} | ({} if attempts is None else {"max_attempts": attempts}) for index, attempts in enumerate(rng.choice((None, 1, 2, 3)) for _ in range(size))]
        target = {"bad_key": (0, "bogus", 1), "attempts": (0, "max_attempts", rng.choice((0, 17))), "exists": (0, "id", rng.choice(pool or ids)), "dup_id": (-1, "id", ids[0])}.get(fault)
        if target is not None:
            specs[target[0]][target[1]] = target[2]
        specs = [] if fault == "empty" else specs
        err = model.batch_error(specs)
        status, out = ctx.req(phase, seat, "POST", "/tasks", {"tasks": specs})
        if err is None:
            model.add(seat, specs)
        ctx.run.require("tasks_walk.add", "task_response_matches", err is not None or [_pick(view) for view in out.get("tasks") or []] == [model.tasks[spec["id"]] for spec in specs])
        return err, status, out, None, "valid_batch_accepted"
    if phase == "tick":
        ctx.clock.advance(rng.choice((1, 9, 60, 299, 300, 301, 900, 3600)) + rng.randrange(4) / 4)
        model.expire(ctx.clock.now)
        return (None, *ctx.req(phase, seat, "GET", "/tasks"), None, "tick_read_ok")
    if phase in ("claim", "claim_next"):
        open_ids = [tid for tid, task in model.tasks.items() if task["state"] in ("ready", "released", "claimed")]
        tid = None if phase == "claim_next" else rng.choice(open_ids) if open_ids and roll < 0.8 else rng.choice([*model.tasks, "ghost"])
        creator = model.tasks[tid]["creator"] if tid in model.tasks else seat
        actors = None if rng.random() < 0.6 else rng.choice(([creator], [creator], [seat, creator], list(SEATS), "a1", [], ["zz"], [7], [seat, seat], [f"s{index}" for index in range(17)]))
        err, granted = model.claim(seat, tid, ask, actors, now)
        status, out = ctx.req(phase, seat, "POST", f"/tasks/{phase.replace('_', '-')}", {"task_id": tid, "ttl_sec": ask, "from_actors": actors})
        ctx.run.require(f"tasks_walk.{phase}", "claim_next_own_only", tid is not None or actors is not None or not isinstance(out.get("task"), dict) or out["task"].get("creator") == seat, f"task={out.get('task')}")
        return err, status, out, granted, "from_actors_trusts_creator" if tid is not None and actors is not None and creator != seat else "claim_granted"
    claimed, op = [task for task in model.tasks.values() if task["state"] == "claimed"], rng.choice(("renew", "complete", "fail", "release"))
    task, dead = rng.choice(claimed) if claimed else None, rng.choice(sorted(model.dead)) if model.dead else None
    tid, lease, seat = ((task["id"], task["lease_id"], task["holder"] if roll < 0.52 else seat) if task is not None and roll < 0.6
                        else (model.dead[dead], dead, seat) if dead is not None and roll < 0.88 else (rng.choice([*model.tasks, "ghost"]), rng.choice(JUNK_LEASES), seat))
    field, value = {"renew": ("ttl_sec", ask), "complete": ("result", rng.choice((None, {"n": len(model.dead)}))), "fail": ("reason", rng.choice(("boom", None, ""))), "release": ("unused", None)}[op]
    err = model.fence(op, seat, tid, lease, value, now)
    return (err, *ctx.req(phase, seat, "POST", f"/tasks/{op}", {"task_id": tid, "lease_id": lease, field: value}), tid if err is None else None, "fenced_op_applied")


def _tasks_walk(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, model, memo = _Ctx(run, root, "tasks_walk"), _TaskModel(), dict[str, Any](prev={}, seen=set(), max=0, exp={})

    def verify(step: str, phase: str, outcome: Outcome, snap: dict[str, Any]) -> None:
        views, now, expected, tid = snap["tasks"], ctx.clock.now, list(model.tasks.values()), outcome[3]
        if outcome[0] is None and phase in ("claim", "claim_next", "fence"):
            run.require(step, "task_response_matches", _pick(outcome[2].get("task")) == (None if tid is None else model.tasks[tid]), f"tid={tid}")
        byid, diff = {view["id"]: view for view in views}, next((view["id"] for view, want in zip(views, expected, strict=False) if _pick(view) != want), None)
        run.require(step, "task_model_matches", len(views) == len(expected) and diff is None, f"first_diff={diff} n={len(views)}/{len(expected)}")
        run.require(step, "task_graph_acyclic", all(need in byid for view in views for need in view["needs"]) and _kahn({key: list(view["needs"]) for key, view in byid.items()}) is not None)
        run.require(step, "task_never_removed", set(memo["prev"]) <= set(byid))
        bad: dict[str, list[str]] = {name: [] for name in TASK_CHECKS}
        for view in views:
            prev, state, needs = memo["prev"].get(view["id"]), view["state"], [byid[need]["state"] for need in view["needs"] if need in byid]
            met = all(need == "completed" for need in needs)
            for name, ok in zip(TASK_CHECKS, (state in STATES, state in ("waiting", "ready", "failed") if prev is None else (prev == state or (prev, state) in LEGAL), state not in LIVE_STATES or met,
                                              state != "waiting" or (not met and "failed" not in needs), "failed" not in needs or state == "failed",
                                              (state == "claimed") == (view["lease_id"] is not None) == (view["holder"] is not None) == (view["expires_at"] is not None),
                                              view["expires_at"] is None or view["expires_at"] > now), strict=True):
                bad[name] += [] if ok else [view["id"]]
        for name, ids in bad.items():
            run.require(step, name, not ids, ",".join(ids[:8]))
        leases = {view["lease_id"]: view["expires_at"] for view in views if view["lease_id"] is not None}
        moved = [lease for lease, expires in leases.items() if memo["exp"].get(lease) != expires]
        run.require(step, "task_lease_unique", len(leases) == sum(view["lease_id"] is not None for view in views))
        run.require(step, "lease_ttl_capped", all(TTL_MIN_SEC - EPS <= leases[lease] - now <= TTL_MAX_SEC + EPS for lease in moved), f"moved={moved}")
        _monotonic(run, step, "lease_id_monotonic", memo, list(leases))
        memo["exp"], memo["prev"] = leases, {view["id"]: view["state"] for view in views}
    _walk(ctx, rng, rng.randint(140, 180), {"add": 4, "claim": 4, "claim_next": 2, "fence": 6, "tick": 1}, "tasks", lambda phase: _task_act(ctx, model, rng, phase), verify)


class _ClaimModel:
    def __init__(self) -> None:
        self.claims, self.dead, self.next_lease = dict[int, dict[str, Any]](), dict[int, str](), 1

    def expire(self, now: float) -> None:
        for lease in [lease for lease, claim in sorted(self.claims.items()) if claim["expires_at"] <= now]:
            self.dead[lease] = self.claims.pop(lease)["agent"]

    def acquire(self, agent: str, prefix: str | None, bad: str | None, ask: Any, now: float) -> tuple[str | None, int | None]:
        ttl, mine = _ttl(ask, claims.TTL_MIN_SEC, claims.TTL_MAX_SEC), [lease for lease, claim in sorted(self.claims.items()) if claim["agent"] == agent]
        same = next((lease for lease in mine if self.claims[lease]["prefix"] == prefix), None)
        clash = prefix is not None and any(claim["agent"] != agent and _overlap(prefix, claim["prefix"]) for claim in self.claims.values())
        err = ((bad or "invalid_ttl") if prefix is None or ttl is None else None if same is not None else "path_claim_conflict" if clash
               else "claim_limit" if len(mine) >= claims.MAX_CLAIMS_PER_AGENT else "claim_table_full" if len(self.claims) >= claims.MAX_CLAIMS_TOTAL else None)
        if err is not None or prefix is None or ttl is None:
            return err, None
        lease = self.next_lease if same is None else same
        self.next_lease += int(same is None)
        self.claims[lease] = {"lease_id": lease, "agent": agent, "prefix": prefix, "acquired_at": self.claims[same]["acquired_at"] if same is not None else now, "expires_at": round(now + ttl, 6), "ttl_sec": ttl}
        return None, lease

    def fence(self, op: str, agent: str, lease: Any, ask: Any, now: float) -> str | None:
        ttl, claim = _ttl(ask, claims.TTL_MIN_SEC, claims.TTL_MAX_SEC), self.claims.get(lease) if isinstance(lease, int) and not isinstance(lease, bool) else None
        err = ("invalid_lease_id" if isinstance(lease, bool) or not isinstance(lease, int) else "stale_lease_fence" if claim is None else "lease_not_owned" if claim["agent"] != agent
               else "invalid_ttl" if op == "renew" and ttl is None else None)
        if err is None and op == "release":
            self.dead[lease] = self.claims.pop(lease)["agent"]
        elif err is None and claim is not None:
            claim.update(expires_at=round(now + (ttl or 0.0), 6), ttl_sec=ttl)
        return err


def _claim_act(ctx: _Ctx, model: _ClaimModel, rng: random.Random, phase: str) -> Outcome:
    agent, ask, now, roll = rng.choice(CLAIM_SEATS[: rng.choice((2, 10))]), _ask(rng), ctx.clock.now, rng.random()
    if phase == "tick":
        ctx.clock.advance(rng.choice((5, 60, 150, 299.5, 300, 400)))
        model.expire(ctx.clock.now)
        return (None, *ctx.req(phase, agent, "GET", "/claims"), None, "tick_read_ok")
    if phase == "acquire":
        base, hostile = f"p{rng.randrange(40)}", rng.choice(HOSTILE)
        raw, norm, bad = (hostile[0], None, hostile[1]) if roll < 0.25 else (*rng.choice(((base, base), (base + "/", base), (base + "/s", base + "/s"), (f" {base}/s/f.py ", base + "/s/f.py"), ("r" * 256, "r" * 256))), None)
        err, lease = model.acquire(agent, norm, bad, ask, now)
        return (err, *ctx.req(phase, agent, "POST", "/claims/acquire", {"prefix": raw, "ttl_sec": ask}), lease, "claim_granted")
    live, dead = rng.choice(sorted(model.claims)) if model.claims else None, rng.choice(sorted(model.dead)) if model.dead else None
    lease, agent = ((live, model.claims[live]["agent"] if roll < 0.5 else agent) if live is not None and roll < 0.6
                    else (dead, model.dead[dead]) if dead is not None and roll < 0.85 else (rng.choice(("7", True, None, 10**6)), agent))
    err = model.fence(phase, agent, lease, ask, now)
    return (err, *ctx.req(phase, agent, "POST", f"/claims/{phase}", {"lease_id": lease, "ttl_sec": ask}), lease, "claim_fenced_op_applied")


def _claims_walk(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, model, memo = _Ctx(run, root, "claims_walk", seats=CLAIM_SEATS), _ClaimModel(), {"seen": set(), "max": 0}

    def verify(step: str, phase: str, outcome: Outcome, snap: dict[str, Any]) -> None:
        held, now, (err, _, out, lease, _) = snap["claims"], ctx.clock.now, outcome
        if err is None and phase != "tick":
            got, want = (out.get("lease_id"), lease) if phase == "release" else (out.get("claim"), model.claims.get(lease))
            run.require(step, "claim_response_matches", got == want, f"lease={lease}")
        run.require(step, "claim_model_matches", held == [model.claims[key] for key in sorted(model.claims)], f"n={len(held)}/{len(model.claims)}")
        clash = [(left["lease_id"], right["lease_id"]) for index, left in enumerate(held) for right in held[index + 1:] if left["agent"] != right["agent"] and _overlap(left["prefix"], right["prefix"])]
        run.require(step, "claim_no_overlap", not clash, f"clash={clash[:4]}")
        run.require(step, "claim_limits_hold", max(Counter(claim["agent"] for claim in held).values(), default=0) <= claims.MAX_CLAIMS_PER_AGENT and len(held) <= claims.MAX_CLAIMS_TOTAL)
        run.require(step, "claim_ttl_capped", all(claims.TTL_MIN_SEC <= claim["ttl_sec"] <= claims.TTL_MAX_SEC and claim["expires_at"] <= now + claims.TTL_MAX_SEC + EPS for claim in held))
        run.require(step, "claim_expiry_frees", all(claim["expires_at"] > now for claim in held))
        _monotonic(run, step, "claim_lease_monotonic", memo, [claim["lease_id"] for claim in held])
    _walk(ctx, rng, rng.randint(120, 160), {"acquire": 9, "renew": 2, "release": 1, "tick": 1}, "claims", lambda phase: _claim_act(ctx, model, rng, phase), verify)


def _idempotency_walk(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, step = _Ctx(run, root, "idempotency_walk", config=CoordConfig(rate_capacity=0, max_idempotency_keys_per_seat=IDEM_CAP)), "idempotency_walk.post"
    model: dict[str, list[tuple[Any, ...]]] = {seat: [] for seat in SEATS}
    effects = (ctx.world.tasks.snapshot, ctx.world.claims.snapshot, ctx.world.inbox.snapshot)
    for _ in range(rng.randint(80, 110)):
        seat, (path, kind), roll = rng.choice(SEATS[:3]), rng.choice((("/msg", "msg"), ("/tasks", "tasks"), ("/claims/acquire", "claims.acquire"))), rng.random()
        body = {"msg": {"text": rng.choice(("hi", "yo"))}, "tasks": {"tasks": [{"id": rng.choice(("i1", "i2", "i3"))}]}, "claims.acquire": {"prefix": rng.choice(("k1", "k2", "k1/x"))}}[kind]
        key: Any = rng.choice(GOOD_KEYS) if roll < 0.8 else (None if roll < 0.88 else rng.choice(BAD_KEYS))
        entry, before = next((item for item in model[seat] if item[:2] == (kind, key)), None), [snapshot() for snapshot in effects]
        status, out = ctx.req("post", seat, "POST", path, body, key)
        same = [snapshot() for snapshot in effects] == before
        if key is not None and key not in GOOD_KEYS:
            run.require(step, "idempotency_invalid_key_400", status == 400 and out.get("error") == "invalid_idempotency_key" and same)
        elif entry is not None and entry[2] == body:
            run.require(step, "idempotent_replay_exact", (status, out) == entry[3:], f"status={status}")
            run.require(step, "idempotent_replay_no_side_effect", same)
        elif entry is not None:
            run.require(step, "idempotency_conflict_409", status == 409 and out.get("error") == "idempotency_key_conflict" and same)
        else:
            run.require(step, "idempotency_scoped_miss_executes", out.get("error") not in ("idempotency_key_conflict", "invalid_idempotency_key"))
            model[seat] = [*model[seat], (kind, key, body, status, out)][-IDEM_CAP:] if key is not None and 200 <= status < 300 else model[seat]
        cached = ctx.world.idempotency.snapshot()["seats"].get(seat, [])
        run.require(step, "idempotency_bound_and_eviction", [(item["route"], item["key"]) for item in cached] == [item[:2] for item in model[seat]] and len(cached) <= IDEM_CAP)
    ctx.finish()


class _RateModel:
    def __init__(self, capacity: int, refill: float, window: float) -> None:
        self.cap, self.rate, self.window_us, self.tokens = capacity * MICRO, Fraction(refill), round(window * MICRO), dict[str, tuple[Fraction, int]]()
        self.windows, self.pending, self.denied = dict[str, int](), Counter[str](), Counter[str]()

    def take(self, seat: str, now_us: int) -> tuple[bool, float, bool, int]:
        tokens, last = self.tokens.get(seat, (Fraction(self.cap), now_us))
        effective = max(now_us, last)
        exact = min(Fraction(self.cap), tokens + (effective - last) * self.rate)
        if exact >= MICRO:
            self.tokens[seat] = (exact - MICRO, effective)
            return True, 0.0, False, 0
        start, pending = self.windows.get(seat), self.pending[seat]
        opened, self.denied[seat] = max(now_us, start or 0), self.denied[seat] + 1
        emit = start is None or opened - start >= self.window_us
        self.windows[seat], self.pending[seat] = (opened, 0) if emit else (start or 0, pending + 1)
        return False, (math.ceil((MICRO - exact) / self.rate) + effective - now_us) / MICRO, emit, pending if emit else pending + 1


def _rate_request(ctx: _Ctx, model: _RateModel, seat: str, phase: str) -> tuple[int, dict[str, Any]]:
    world, step, now_us, seq = ctx.world, f"rate_walk.{phase}", round(ctx.clock.now * MICRO), ctx.world.seq
    grant, retry, emit, dropped = model.take(seat, now_us)
    status, out = ctx.req(phase, seat, "GET", "/rules")
    ok = status == 200 if grant else (status == 429 and retry > 0 and out.get("retry_after_sec") == retry and out.get("dropped_count") == dropped)
    ctx.run.require(step, "rate_model_matches", ok, f"grant={grant} retry={retry} status={status} out={out.get('retry_after_sec')}")
    ctx.run.require(step, "rate_coalesced_event", world.seq - seq == int(grant or emit), f"delta={world.seq - seq}")
    bucket = world.bucket.snapshot()["seats"] if world.bucket is not None else {}
    exact = all(state["tokens_micro"] <= model.cap and state["tokens_micro"] == math.floor(model.tokens[name][0]) for name, state in bucket.items())
    ctx.run.require(step, "rate_tokens_capped", exact and set(bucket) == set(model.tokens))
    return status, out


def _rate_walk(run: SimRun, rng: random.Random, root: Path) -> None:
    capacity, refill, window, seats = rng.randint(2, 5), rng.choice((0.25, 0.5, 1.0, 2.0)), rng.choice((1.0, 2.5, 5.0)), SEATS[:3]
    ctx, model = _Ctx(run, root, "rate_walk", config=CoordConfig(rate_capacity=capacity, rate_refill_per_sec=refill, rate_window_sec=window)), _RateModel(capacity, refill, window)
    for seat in rng.sample(seats, len(seats)):
        grants = sum(_rate_request(ctx, model, seat, "burst")[0] == 200 for _ in range(capacity + 2))
        run.require("rate_walk.burst", "rate_burst_exact_capacity", grants == capacity, f"grants={grants} capacity={capacity}")
    for _ in range(rng.randint(50, 80)):
        seat, roll = rng.choice(seats), rng.random()
        status, out = _rate_request(ctx, model, seat, "walk") if roll >= 0.3 else (0, {})
        if status == 429 and roll < 0.5:
            ctx.clock.advance(out["retry_after_sec"])
            run.require("rate_walk.retry", "rate_retry_after_grants", _rate_request(ctx, model, seat, "retry")[0] == 200)
        ctx.clock.advance(rng.choice((1, 250_000, 1_000_000, 3_000_000, 7_000_000)) / MICRO if roll < 0.3 else 0)
    step, (status, out) = "rate_walk.close", ctx.world.close()
    drained = out.get("rate_limited_dropped", {})
    run.require(step, "rate_drain_matches", status == 200 and drained == {seat: count for seat, count in sorted(model.pending.items()) if count > 0}, f"drained={drained}")
    events = ctx.check_log(step)
    for seat in seats:
        logged = [event for event in events if event["status"] == 429 and event["seat"] == seat]
        total, stamps = len(logged) + sum(event["response"]["dropped_count"] for event in logged) + drained.get(seat, 0), [round(event["t"] * MICRO) for event in logged]
        run.require(step, "rate_denials_accounted", total == model.denied[seat], f"seat={seat} total={total} denied={model.denied[seat]}")
        run.require(step, "rate_one_event_per_window", all(right - left >= model.window_us for left, right in zip(stamps, stamps[1:], strict=False)))
    status, out = ctx.req("close", seats[0], "GET", "/rules")
    run.require(step, "closed_world_410", status == 410 and out.get("error") == "world_closed")
    ctx.finish()
    config = CoordConfig(max_log_bytes=6000, rate_capacity=2, rate_refill_per_sec=0.5, rate_window_sec=30.0)
    storm, step, storm_seats = _Ctx(run, root, "rate_walk", file="storm", config=config), "rate_walk.storm", [rng.choice(("a1", "a2")) for _ in range(rng.randint(80, 200))]
    statuses, sent = [storm.req("storm", seat, "GET", "/rules")[0] for seat in storm_seats], Counter(storm_seats)
    run.require(step, "storm_no_overflow", 507 not in statuses and storm.world.log_intact and storm.world.log_bytes <= config.max_log_bytes)
    run.require(step, "storm_one_event_per_window", storm.world.seq == sum(min(2, n) + int(n > 2) for n in sent.values()), f"seq={storm.world.seq}")
    status, out = storm.world.close()
    run.require(step, "storm_drops_accounted", status == 200 and out.get("rate_limited_dropped", {}) == {seat: n - 3 for seat, n in sorted(sent.items()) if n > 3}, f"out={out}")
    storm.finish()


def _rejection_atomicity(run: SimRun, rng: random.Random, root: Path) -> None:
    ctx, (owner, peer) = _Ctx(run, root, "rejection_atomicity"), rng.sample(SEATS, 2)
    for path, body in (
        ("/tasks", {"id": "t"}), ("/tasks/claim", {"task_id": "t"}), ("/claims/acquire", {"prefix": "src"}),
        ("/barriers/create", {"barrier_id": "b", "required_seats": [owner]}), ("/barriers/arrive", {"barrier_id": "b"}),
        ("/reviews/open", {"review_id": "r", "artifact_id": "art", "digest": "v1", "eligible_reviewers": [peer]}),
        ("/sagas/begin", {"saga_id": "s", "participants": [owner]}),
        ("/sagas/reserve", {"saga_id": "s", "step_id": "one", "resource": "res", "fence_epoch": 1}),
        ("/msg", {"text": "saved"}),
    ):
        status, out = ctx.req("setup", owner, "POST", path, body, "saved")
        run.require(f"{ctx.name}.setup", "fixture_accepted", status == 200, f"{path}: {out}")
    stores = ("tasks", "claims", "inbox", "idempotency", "rate", "barriers", "reviews", "sagas")
    baseline = ctx.world.state_snapshot()
    frozen = {name: _json_bytes(baseline[name]) for name in stores}
    cases: list[tuple[str, str, dict[str, Any], str]] = [
        (owner, "/claims/release", {"lease_id": True}, "invalid_lease_id"),
        (owner, "/tasks", {"tasks": [{"id": "fresh"}, {"id": "x" * 65}]}, "invalid_task_spec"),
        (owner, "/tasks/complete", {"task_id": "t", "lease_id": 1, "result": "é" * 1000}, "invalid_result"),
        (owner, "/msg", {"text": "x" * 2001}, "invalid_text"),
        (peer, "/dm", {"to": owner, "text": "x" * 16384}, "body_too_large"),
        (owner, "/barriers/create", {"barrier_id": "new", "quorum": True}, "invalid_quorum"),
        (peer, "/reviews/vote", {"review_id": "r", "revision": True, "decision": "approve"}, "invalid_revision"),
        (owner, "/sagas/commit", {"saga_id": "s", "fence_epoch": True}, "invalid_fence_epoch"),
    ]
    cases.extend((owner, "/claims/renew", {"lease_id": 1, "ttl_sec": ttl}, "non_finite_number") for ttl in (math.nan, math.inf, -math.inf))
    rng.shuffle(cases)
    for index, (actor, path, body, error) in enumerate(cases, 1):
        phase = f"reject.{index}.{error}"
        status, out = ctx.req(phase, actor, "POST", path, body, "new-key")
        step, after = f"{ctx.name}.{phase}", ctx.world.state_snapshot()
        run.require(step, "rejected_as_specified", status == 400 and out.get("error") == error, f"{path}: {status} {out}")
        changed = [name for name in stores if _json_bytes(after[name]) != frozen[name]]
        run.require(step, "rejected_stores_unchanged", not changed, f"{path}: changed={changed}")
        run.require(step, "one_audit_event_per_rejection", after["seq"] == baseline["seq"] + index and after["logical_tick"] == baseline["logical_tick"] + index)
    ctx.finish()


def _export_containment(run: SimRun, rng: random.Random, root: Path) -> None:
    with TemporaryDirectory(dir=root) as tmp:
        scope = Path(tmp)
        ctx = _Ctx(run, scope, "export_containment")
        text = f"fixture-{rng.getrandbits(32):08x}"
        run.require(ctx.name, "post_accepted", ctx.req("seed", rng.choice(SEATS), "POST", "/msg", {"text": text})[0] == 200)
        wal = ctx.world.events_path
        assert wal is not None
        before = ctx.world.state_digest(), _json_bytes(ctx.world.events), wal.read_bytes()
        for label, service in (("control", "coordkit"), ("component", "coordkit"), ("filename", "coordkit"), ("segment", "nested/../svc")):
            dest, step = scope / label, f"{ctx.name}.{label}"
            fixture, service_dir = dest / "fixture", dest / "system" / "coordkit"
            if label in ("component", "filename"):
                fixture.mkdir(parents=True)
                marker = fixture / "posts.jsonl"
                marker.write_bytes(b"untouched")
                link = service_dir if label == "component" else service_dir / "posts.jsonl"
                link.parent.mkdir(parents=True)
                link.symlink_to(fixture if label == "component" else marker, target_is_directory=label == "component")
            try:
                manifest = export_system_snapshot(ctx.world, dest, service_name=service, extra_secrets=(text,))
            except ValueError as exc:
                run.require(step, "valid_export_accepted", label != "control", str(exc))
            else:
                run.require(step, "unsafe_export_refused", label == "control")
                if label == "control":
                    posts = (service_dir / "posts.jsonl").read_bytes()
                    run.require(step, "control_matches_source", manifest["world_state_digest"] == f"sha256:{before[0]}" and text.encode() not in posts and b"[REDACTED]" in posts)
            if label in ("component", "filename"):
                run.require(step, "fixture_unchanged", link.is_symlink() and tuple(fixture.iterdir()) == (marker,) and marker.read_bytes() == b"untouched")
            if label == "segment":
                run.require(step, "invalid_segment_writes_nothing", not dest.exists())
            run.require(step, "export_is_read_only", before == (ctx.world.state_digest(), _json_bytes(ctx.world.events), wal.read_bytes()))
        ctx.finish()


def _cycle_order(run: SimRun, rng: random.Random, root: Path) -> None:
    nodes = rng.sample([f"s{i:02d}" for i in range(15)], 15)
    hub, layers = nodes[0], [nodes[i:i + 2] for i in range(1, 15, 2)]
    graph = {node: sorted(targets) for layer, targets in zip([[hub], *layers], [*layers, [hub]], strict=True) for node in layer}
    expected: list[tuple[str, ...]] = []
    for path in product(*layers):
        cycle = (hub, *path)
        start = cycle.index(min(cycle))
        expected.append(cycle[start:] + cycle[:start])
    expected.sort()
    for phase in ("cyclic", "acyclic"):
        if phase == "acyclic":
            for node in layers[-1]:
                graph[node] = []
            expected = []
        for limit in (1, 64, 128):
            step = f"cycle_order.{phase}.{limit}"
            found = find_cycles(graph, limit)
            run.require(step, "cycle_prefix_matches_oracle", found == expected[:limit], f"found={len(found)} expected={len(expected[:limit])}")
            run.require(step, "map_order_changes_nothing", found == find_cycles(dict(reversed(graph.items())), limit))
            run.note([step, hashlib.sha256(_json_bytes(found)).hexdigest()])


def _delivery_walk(run: SimRun, rng: random.Random, root: Path) -> None:
    faults = rng.sample(["lost_request", "lost_reply"] * 3, 6)
    plan = [(fault, *rng.sample(SEATS, 2), f"café-{rng.getrandbits(32):08x}") for fault in faults]
    traces = []
    for mode in ("live", "restart"):
        ctx = _Ctx(run, root, "delivery_walk", file=mode)
        wal = ctx.world.events_path
        assert wal is not None
        messages, tick = [], 1
        for index, (fault, sender, recipient, text) in enumerate(plan, 1):
            phase, key = f"{mode}.{index}.{fault}", f"dm-{index}"
            step = f"{ctx.name}.{phase}"
            if fault == "lost_reply":
                ctx.req(phase, sender, "POST", "/dm", {"to": recipient, "text": text}, key)
            if mode == "restart":
                original = wal.read_bytes()
                ctx.world = CoordWorld.recover_from_log(wal, seats=SEATS, config=QUIET, clock=ctx.clock)
                run.require(step, "recovery_preserves_wal", wal.read_bytes() == original)
            messages.append({"id": index, "from": sender, "to": recipient, "text": text, "epoch": 1, "logical_tick": tick})
            reply = ctx.req(phase, sender, "POST", "/dm", {"text": text, "to": recipient}, key)
            run.require(step, "retry_returns_original_receipt", reply == (200, messages[-1]), str(reply))
            run.require(step, "one_delivery_per_key", ctx.world.inbox.snapshot()["dms"] == messages)
            tick += 1 + (fault == "lost_reply")
        traces.append((wal.read_bytes(), ctx.world.state_digest()))
        ctx.finish()
    run.require("delivery_walk.replay", "restart_matches_uninterrupted", traces[0] == traces[1])


CORE_SCENARIOS: tuple[tuple[str, Scenario], ...] = (
    ("tasks_walk", _tasks_walk), ("claims_walk", _claims_walk), ("idempotency_walk", _idempotency_walk), ("rate_walk", _rate_walk),
    ("rejection_atomicity", _rejection_atomicity), ("export_containment", _export_containment), ("cycle_order", _cycle_order), ("delivery_walk", _delivery_walk),
)
