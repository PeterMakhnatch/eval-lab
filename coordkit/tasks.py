from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .codec import Reject, canonical_json, clamp_ttl, clean_str, json_safe, strict_int

MAX_TASKS = 512
MAX_NEEDS = 32
MAX_BATCH = 64
MAX_ATTEMPTS_DEFAULT = 3
MAX_ATTEMPTS_CAP = 16
TTL_MIN_SEC = 10
TTL_DEFAULT_SEC = 300
TTL_MAX_SEC = 3600
STATES = ("waiting", "ready", "claimed", "completed", "failed", "released")

MAX_ACTORS = 4096
MAX_ACTOR_CHARS = 64
MAX_KEY_CHARS = 64
MAX_FROM_ACTORS = 16
MAX_TITLE_CHARS = 200
MAX_REASON_CHARS = 200
MAX_RESULT_BYTES = 2000
MAX_RESULT_DEPTH = 8
SPEC_KEYS = ("id", "title", "needs", "max_attempts")
CLAIMABLE = ("ready", "released")
TASK_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")

View = dict[str, Any]
Views = list[View]
Spec = tuple[str | None, str, tuple[str, ...], int]
Ids = list[str]
RawIds = list[str | None]


@dataclass(slots=True)
class _Task:
    id: str
    creator: str
    title: str
    needs: tuple[str, ...]
    max_attempts: int
    created_seq: int
    state: str
    failed_reason: str | None = None
    attempts: int = 0
    holder: str | None = None
    lease_id: int | None = None
    expires_at: float | None = None
    result_json: str | None = None


def _view(task: _Task) -> View:
    return {
        "id": task.id,
        "creator": task.creator,
        "title": task.title,
        "needs": list(task.needs),
        "state": task.state,
        "attempts": task.attempts,
        "max_attempts": task.max_attempts,
        "holder": task.holder,
        "lease_id": task.lease_id,
        "expires_at": task.expires_at,
        "created_seq": task.created_seq,
        "result": None if task.result_json is None else json.loads(task.result_json),
        "failed_reason": task.failed_reason,
    }


def _is_task_id(raw: Any) -> bool:
    return isinstance(raw, str) and TASK_ID_RE.fullmatch(raw) is not None


def _parse_needs(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)) or len(raw) > MAX_NEEDS:
        raise Reject(400, "invalid_task_spec", key="needs")
    if not all(_is_task_id(need) for need in raw) or len(set(raw)) != len(raw):
        raise Reject(400, "invalid_task_spec", key="needs")
    return tuple(raw)


def _parse_spec(spec: Any) -> Spec:
    if not isinstance(spec, Mapping):
        raise Reject(400, "invalid_task_spec", key=None)
    for key in spec:
        if not isinstance(key, str) or key not in SPEC_KEYS:
            raise Reject(400, "invalid_task_spec", key=clean_str(key, MAX_KEY_CHARS))
    raw_id, raw_title, raw_max = spec.get("id"), spec.get("title"), spec.get("max_attempts")
    if raw_id is not None and not _is_task_id(raw_id):
        raise Reject(400, "invalid_task_spec", key="id")
    title = "" if raw_title is None else clean_str(raw_title, MAX_TITLE_CHARS, allow_empty=True)
    if title is None:
        raise Reject(400, "invalid_task_spec", key="title")
    needs = _parse_needs(spec.get("needs"))
    max_attempts = MAX_ATTEMPTS_DEFAULT if raw_max is None else strict_int(raw_max)
    if max_attempts is None or not 1 <= max_attempts <= MAX_ATTEMPTS_CAP:
        raise Reject(400, "invalid_task_spec", key="max_attempts")
    return raw_id, title, needs, max_attempts


def _topo_order(ids: list[str], needs: dict[str, tuple[str, ...]]) -> list[str]:
    assert len(ids) <= MAX_BATCH and len(needs) == len(ids)
    indegree = dict.fromkeys(ids, 0)
    children: dict[str, list[str]] = {tid: [] for tid in ids}
    for tid in ids:
        for need in needs[tid]:
            if need in indegree:
                indegree[tid] += 1
                children[need].append(tid)
    order = [tid for tid in ids if indegree[tid] == 0]
    head = 0
    while head < len(order):
        assert head < len(ids)
        for child in children[order[head]]:
            indegree[child] -= 1
            if indegree[child] == 0:
                order.append(child)
        head += 1
    if len(order) != len(ids):
        raise Reject(409, "needs_cycle", cycle=sorted(tid for tid in ids if indegree[tid] > 0))
    return order


def _result_json(result: Any) -> str | None:
    if result is None:
        return None
    try:
        text = canonical_json(json_safe(result, MAX_RESULT_DEPTH, MAX_RESULT_BYTES))
    except (TypeError, ValueError):
        raise Reject(400, "invalid_result") from None
    if len(text.encode("utf-8")) > MAX_RESULT_BYTES:
        raise Reject(400, "invalid_result")
    return text


class TaskDagStore:
    def __init__(self, actors: Sequence[str] | None = None) -> None:
        if actors is not None:
            assert not isinstance(actors, str) and len(actors) <= MAX_ACTORS
            assert all(isinstance(actor, str) and clean_str(actor) == actor for actor in actors)
            assert len(set(actors)) == len(actors)
        self._actors = None if actors is None else frozenset(actors)
        self._tasks: dict[str, _Task] = {}
        self._dependents: dict[str, list[str]] = {}
        self._next_seq = 1
        self._next_lease = 1

    def _known(self, actor: Any) -> bool:
        if not isinstance(actor, str):
            return False
        if self._actors is not None:
            return actor in self._actors
        return clean_str(actor, MAX_ACTOR_CHARS) == actor

    def _actor(self, raw: Any) -> str:
        if not self._known(raw):
            raise Reject(400, "invalid_actor")
        return raw

    def _trusted(self, caller: str, from_actors: Any) -> frozenset[str]:
        if from_actors is None:
            return frozenset((caller,))
        if not isinstance(from_actors, (list, tuple)) or not 1 <= len(from_actors) <= MAX_FROM_ACTORS:
            raise Reject(400, "invalid_from_actors")
        if not all(self._known(actor) for actor in from_actors) or len(set(from_actors)) != len(from_actors):
            raise Reject(400, "invalid_from_actors")
        return frozenset(from_actors)

    def _task(self, task_id: Any) -> _Task:
        task = self._tasks.get(task_id) if isinstance(task_id, str) else None
        if task is None:
            raise Reject(404, "unknown_task")
        return task

    def _check(self) -> None:
        assert len(self._tasks) <= MAX_TASKS and len(self._dependents) == len(self._tasks)
        assert self._next_seq == len(self._tasks) + 1
        leases: set[int] = set()
        for task in self._tasks.values():
            needs = [self._tasks[need].state for need in task.needs]
            met = all(state == "completed" for state in needs)
            leased = (task.holder is not None, task.lease_id is not None, task.expires_at is not None)
            assert task.state in STATES and leased == (task.state == "claimed",) * 3
            assert (task.state == "failed") == (task.failed_reason is not None)
            assert "failed" not in needs or task.state == "failed"
            assert task.state == "failed" or met == (task.state != "waiting")
            assert task.result_json is None or task.state == "completed"
            assert 0 <= task.attempts <= task.max_attempts <= MAX_ATTEMPTS_CAP
            assert task.attempts < task.max_attempts or task.state == "failed"
            if task.lease_id is not None:
                assert 1 <= task.lease_id < self._next_lease and task.lease_id not in leases
                leases.add(task.lease_id)

    def _batch_ids(self, raw_ids: RawIds) -> Ids:
        taken: set[str] = set()
        for raw in raw_ids:
            if raw is not None:
                if raw in taken or raw in self._tasks:
                    raise Reject(409, "task_exists", id=raw)
                taken.add(raw)
        ids: list[str] = []
        for offset, raw in enumerate(raw_ids):
            number = self._next_seq + offset
            tid = raw
            while tid is None:
                assert number <= self._next_seq + MAX_TASKS + 2 * MAX_BATCH
                candidate = f"task-{number:04d}"
                if candidate in taken or candidate in self._tasks:
                    number += 1
                else:
                    tid = candidate
                    taken.add(candidate)
            ids.append(tid)
        return ids

    def _initial_states(self, order: Ids, needs: dict[str, tuple[str, ...]]) -> dict[str, str]:
        states: dict[str, str] = {}
        for tid in order:
            seen = [states[need] if need in states else self._tasks[need].state for need in needs[tid]]
            if "failed" in seen:
                states[tid] = "failed"
            elif all(state == "completed" for state in seen):
                states[tid] = "ready"
            else:
                states[tid] = "waiting"
        return states

    def add_many(self, creator: Any, specs: Any, now: float) -> Views:
        self.expire(now)
        owner = self._actor(creator)
        if not isinstance(specs, (list, tuple)) or not 1 <= len(specs) <= MAX_BATCH:
            raise Reject(400, "invalid_batch")
        parsed = [_parse_spec(spec) for spec in specs]
        ids = self._batch_ids([spec[0] for spec in parsed])
        needs = {tid: spec[2] for tid, spec in zip(ids, parsed, strict=True)}
        for tid in ids:
            for need in needs[tid]:
                if need not in needs and need not in self._tasks:
                    raise Reject(400, "unknown_need", need=need)
        if len(self._tasks) + len(ids) > MAX_TASKS:
            raise Reject(429, "task_table_full")
        states = self._initial_states(_topo_order(ids, needs), needs)
        for tid, spec in zip(ids, parsed, strict=True):
            reason = "dependency_failed" if states[tid] == "failed" else None
            self._tasks[tid] = _Task(tid, owner, spec[1], spec[2], spec[3], self._next_seq, states[tid], reason)
            self._dependents[tid] = []
            self._next_seq += 1
        for tid in ids:
            for need in needs[tid]:
                self._dependents[need].append(tid)
        self._check()
        return [_view(self._tasks[tid]) for tid in ids]

    def add(self, creator: Any, spec: Any, now: float) -> View:
        return self.add_many(creator, [spec], now)[0]

    def _fail(self, task: _Task, reason: str) -> Sequence[_Task]:
        task.state, task.failed_reason = "failed", reason
        task.holder = task.lease_id = task.expires_at = None
        queue = [task]
        head = 0
        while head < len(queue):
            assert head < MAX_TASKS
            for dep_id in self._dependents[queue[head].id]:
                dep = self._tasks[dep_id]
                if dep.state == "waiting":
                    dep.state, dep.failed_reason = "failed", "dependency_failed"
                    queue.append(dep)
                assert dep.state == "failed"
            head += 1
        return sorted(queue[1:], key=lambda dep: dep.created_seq)

    def expire(self, now: float) -> Views:
        assert isinstance(now, (int, float)) and not isinstance(now, bool) and math.isfinite(now) and now >= 0
        due = [task for task in self._tasks.values() if task.expires_at is not None and task.expires_at <= now]
        records: Views = []
        for task in due:
            assert task.state == "claimed"
            task.attempts += 1
            record = {"task_id": task.id, "outcome": "requeued", "holder": task.holder, "lease_id": task.lease_id}
            record["attempts"] = task.attempts
            records.append(record)
            task.holder = task.lease_id = task.expires_at = None
            if task.attempts < task.max_attempts:
                task.state = "ready"
                continue
            record["outcome"] = "failed"
            for dep in self._fail(task, "attempts_exhausted"):
                cascade = {"task_id": dep.id, "outcome": "dependency_failed", "holder": None, "lease_id": None}
                cascade["attempts"] = dep.attempts
                records.append(cascade)
        if due:
            self._check()
        return records

    def _grant(self, task: _Task, holder: str, now: float, ttl: float) -> View:
        assert task.state in CLAIMABLE
        task.state, task.holder, task.lease_id = "claimed", holder, self._next_lease
        task.expires_at = round(now + ttl, 6)
        self._next_lease += 1
        self._check()
        return _view(task)

    def claim(self, caller: Any, task_id: Any, now: float, ttl_sec: Any = None, from_actors: Any = None) -> View:
        self.expire(now)
        holder = self._actor(caller)
        trusted = self._trusted(holder, from_actors)
        ttl = clamp_ttl(ttl_sec, TTL_MIN_SEC, TTL_DEFAULT_SEC, TTL_MAX_SEC)
        task = self._task(task_id)
        if task.creator not in trusted:
            raise Reject(403, "untrusted_creator", creator=task.creator)
        if task.state not in CLAIMABLE:
            raise Reject(409, "task_not_claimable", state=task.state, holder=task.holder)
        return self._grant(task, holder, now, ttl)

    def claim_next(self, caller: Any, now: float, ttl_sec: Any = None, from_actors: Any = None) -> View | None:
        self.expire(now)
        holder = self._actor(caller)
        trusted = self._trusted(holder, from_actors)
        ttl = clamp_ttl(ttl_sec, TTL_MIN_SEC, TTL_DEFAULT_SEC, TTL_MAX_SEC)
        for task in self._tasks.values():
            if task.state in CLAIMABLE and task.creator in trusted:
                return self._grant(task, holder, now, ttl)
        return None

    def _fenced(self, caller: Any, task_id: Any, lease_id: Any, now: float) -> _Task:
        self.expire(now)
        holder = self._actor(caller)
        task = self._task(task_id)
        if strict_int(lease_id) is None:
            raise Reject(400, "invalid_lease_id")
        if task.state != "claimed" or task.lease_id != lease_id:
            raise Reject(409, "stale_lease_fence", current_lease_id=task.lease_id, state=task.state)
        if task.holder != holder:
            raise Reject(403, "lease_not_owned", holder=task.holder)
        return task

    def renew(self, caller: Any, task_id: Any, lease_id: Any, now: float, ttl_sec: Any = None) -> View:
        task = self._fenced(caller, task_id, lease_id, now)
        ttl = clamp_ttl(ttl_sec, TTL_MIN_SEC, TTL_DEFAULT_SEC, TTL_MAX_SEC)
        task.expires_at = round(now + ttl, 6)
        self._check()
        return _view(task)

    def complete(self, caller: Any, task_id: Any, lease_id: Any, now: float, result: Any = None) -> View:
        task = self._fenced(caller, task_id, lease_id, now)
        stored = _result_json(result)
        task.state, task.result_json = "completed", stored
        task.holder = task.lease_id = task.expires_at = None
        for dep_id in self._dependents[task.id]:
            dep = self._tasks[dep_id]
            if dep.state == "waiting" and all(self._tasks[need].state == "completed" for need in dep.needs):
                dep.state = "ready"
        self._check()
        return _view(task)

    def fail(self, caller: Any, task_id: Any, lease_id: Any, now: float, reason: Any = None) -> View:
        task = self._fenced(caller, task_id, lease_id, now)
        self._fail(task, clean_str(reason, MAX_REASON_CHARS) or "failed")
        self._check()
        return _view(task)

    def release(self, caller: Any, task_id: Any, lease_id: Any, now: float) -> View:
        task = self._fenced(caller, task_id, lease_id, now)
        task.state = "released"
        task.holder = task.lease_id = task.expires_at = None
        self._check()
        return _view(task)

    def get(self, task_id: Any) -> View:
        return _view(self._task(task_id))

    def list(self, state: Any = None) -> Views:
        if state is not None and (not isinstance(state, str) or state not in STATES):
            raise Reject(400, "invalid_state")
        return [_view(task) for task in self._tasks.values() if state is None or task.state == state]

    def counts(self) -> dict[str, int]:
        out = dict.fromkeys(STATES, 0)
        for task in self._tasks.values():
            out[task.state] += 1
        return out

    def snapshot(self) -> View:
        tasks = [_view(task) for task in self._tasks.values()]
        return {"next_seq": self._next_seq, "next_lease_id": self._next_lease, "tasks": tasks}
