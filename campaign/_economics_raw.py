from __future__ import annotations

import math
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from campaign._economics_io import InputError, _directory, input_stat, read_ledger, read_object
from campaign._economics_tasks import _label, _task, _task_name
from campaign.cost_of_pass import MAX_ARMS, MAX_COST_USD, MAX_RECORDS, MAX_TASKS, MAX_WAVE
from campaign.plan import base_arm

_MAX_ENTRIES = 1_000_000
_MAX_DEPTH = 64
_MAX_ATTEMPTS = 100_000
PASS_THRESHOLD = 1.0 - 1e-6
_ROLES = {"s1": "solo", "s0k": "silent", "sk": "team", "sk_guard": "team-guard",
          "solo": "solo", "silent": "silent", "team": "team", "team-guard": "team-guard"}
_GUARDS = {"guard", "guarded", "fenced", "fence", "barrier", "interlock", "lockguard", "claimlock", "verified"}


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _role(value: str) -> str | None:
    low = value.casefold()
    if low in _ROLES:
        return _ROLES[low]
    tokens = set(re.split(r"[^a-z0-9]+", low))
    if "s1" in tokens or "solo" in tokens:
        return "solo"
    if tokens & {"s0k", "silent", "indep", "independent", "nochannel"}:
        return "silent"
    if "skguard" in tokens or (tokens & {"sk", "team"} and tokens & _GUARDS):
        return "team-guard"
    if tokens & {"sk", "team", "coord", "coordinated"}:
        return "team"
    return None


def _number(value: Any, *, cost: bool = False) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not -MAX_COST_USD <= value <= MAX_COST_USD:
        raise InputError("invalid numeric raw evidence")
    if not math.isfinite(value) or (cost and value < 0):
        raise InputError("invalid numeric raw evidence")
    return float(value)


def _count(value: Any, limit: int = _MAX_ATTEMPTS) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= limit:
        raise InputError("invalid count in raw evidence")
    return value


def _entries(value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, (list, dict)) or len(value) > _MAX_ATTEMPTS:
        raise InputError("invalid raw evidence collection")
    return list(value.values()) if isinstance(value, dict) else value


def _read(folder: Path, name: str, files: set[str]) -> dict[str, Any]:
    return read_object(folder / name) if name in files else {}


def _declared_class(doc: dict[str, Any]) -> str | None:
    for key in ("arm_class", "role", "comms_mode"):
        if (label := _label(doc.get(key))) is not None:
            return _ROLES.get(label.casefold(), label)
    isolation = _obj(doc.get("isolation"))
    mode = _label(isolation.get("comms_mode"))
    return _ROLES.get(mode.casefold(), mode) if mode else None


@dataclass(frozen=True)
class Arm:
    ident: str
    cls: str
    wave: int


def _arm(source: str, docs: tuple[dict[str, Any], ...], matrix: dict[str, dict[str, Any]]) -> Arm:
    declared = matrix.get(base_arm(source), {})
    docs = (*docs, declared)
    ident = next((v for d in docs if (v := _label(d.get("arm_id"))) is not None), base_arm(source))
    cls = next((v for d in docs if (v := _declared_class(d)) is not None), None)
    wave = next((v for d in docs if (v := _count(d.get("wave"), MAX_WAVE)) is not None), 0)
    return Arm(ident, cls or _role(ident) or _role(source) or "unknown", wave)


def _matrix(root: Path, files: set[str]) -> dict[str, dict[str, Any]]:
    doc = _read(root, "matrix.json", files)
    if not doc:
        return {}
    out: dict[str, dict[str, Any]] = {}
    arms = doc.get("arms")
    if not isinstance(arms, list) or not 1 <= len(arms) <= MAX_ARMS:
        raise InputError("invalid matrix arms")
    for row in arms:
        name = _label(_obj(row).get("name"))
        if name is None or name in out:
            raise InputError("invalid or duplicate matrix arm")
        out[name] = row
    return out


def _reward(folder: Path, result: dict[str, Any]) -> float | None:
    if result.get("reward_valid") is False:
        return None
    if result.get("reward_valid") is not True:
        scopes = [result, *_entries(result.get("seat_results")), *_entries(result.get("step_results"))]
        for scope in scopes:
            exception = _obj(scope).get("exception_info")
            if exception and _obj(_obj(exception).get("policy")).get("has_valid_reward") is not True:
                return None
    verifier = _obj(result.get("verifier_result"))
    values = _obj(verifier.get("rewards"))
    raw = values.get("reward", verifier.get("reward", result.get("reward")))
    if raw is None and len(values) == 1:
        raw = next(iter(values.values()))
    reward = _number(raw)
    path = folder / "verifier" / "reward.json"
    if os.path.lexists(path):
        file_reward = _number(read_object(path).get("reward"))
        if reward is not None and file_reward is not None and reward != file_reward:
            return None
        if file_reward is not None:
            reward = file_reward
    return reward


def _cost_value(box: dict[str, Any]) -> float | None:
    cost = _number(box.get("cost_usd"), cost=True)
    if cost == 0 and any((_count(box.get(k), 10**12) or 0) > 0
                         for k in ("n_input_tokens", "n_cache_tokens", "n_output_tokens")):
        return None
    return cost


def _usage(values: Any, nested: str | None = None) -> float | None:
    boxes = _entries(values)
    costs = [_cost_value(_obj(_obj(box).get(nested)) if nested else _obj(box)) for box in boxes]
    return math.fsum(v for v in costs if v is not None) if costs and None not in costs else None


def _consistent(values: list[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    if not known or not math.isclose(min(known), max(known), rel_tol=1e-6, abs_tol=1e-6):
        return None
    return max(known)


def _agent_cost(result: dict[str, Any]) -> float | None:
    agent, system = _obj(result.get("agent_result")), _obj(result.get("system_result"))
    return _consistent([_cost_value(result), _cost_value(agent), _usage(agent.get("model_usage")),
                        _cost_value(system), _cost_value(_obj(system.get("usage"))),
                        _usage(system.get("agents"), "usage")])


def _trial_cost(config: dict[str, Any], result: dict[str, Any]) -> tuple[float | None, bool]:
    total = _agent_cost(result)
    seats = _entries(result.get("seat_results"))
    if not seats:
        return total, total is not None
    prices = [_agent_cost(_obj(seat)) for seat in seats]
    subtotal = math.fsum(v for v in prices if v is not None) if any(v is not None for v in prices) else None
    participants = _entries(config.get("participants") or _obj(result.get("config")).get("participants"))
    complete = None not in prices and len(seats) >= len(participants)
    if not complete:
        return max(v for v in (subtotal, total) if v is not None) if subtotal is not None or total is not None else None, False
    agreed = _consistent([subtotal, total])
    return agreed if agreed is not None else subtotal, agreed is not None


@dataclass
class Cell:
    attempts: list[float | None] = field(default_factory=list)
    costs: list[float] = field(default_factory=list)
    complete: bool = True

    def observe(self, reward: float | None, cost: float | None, complete: bool) -> None:
        self.attempts.append(reward)
        if cost is not None:
            self.costs.append(cost)
        self.complete &= complete

    def record(self, task: str, arm: Arm) -> dict[str, Any] | None:
        measured = [v for v in self.attempts if v is not None]
        if not measured:
            return None
        return {"task_id": task, "arm_id": arm.ident, "arm_class": arm.cls, "wave": arm.wave,
                "trials": len(measured), "passes": sum(v >= PASS_THRESHOLD for v in measured),
                "cost_usd": math.fsum(self.costs) if self.costs else None, "cost_complete": self.complete}


@dataclass
class Source:
    arm: Arm
    cells: dict[str, Cell] = field(default_factory=dict)
    raw_tasks: dict[str, str] = field(default_factory=dict)
    observed: int = 0
    missing: bool = False

    def observe(self, task: str, reward: float | None, cost: float | None, complete: bool) -> None:
        self.cells.setdefault(task, Cell()).observe(reward, cost, complete)
        self.observed += 1
        if len(self.cells) > MAX_TASKS or self.observed > _MAX_ATTEMPTS:
            raise InputError("raw evidence exceeds task or attempt limit")


@dataclass
class Job:
    source: str
    config: dict[str, Any]
    result: dict[str, Any]
    counts: dict[str, int] = field(default_factory=dict)
    arm: Arm | None = None


@dataclass
class Scan:
    root: Path
    matrix: dict[str, dict[str, Any]] = field(default_factory=dict)
    sources: dict[tuple[str, str], Source] = field(default_factory=dict)
    reasons: set[str] = field(default_factory=set)
    trial_ids: set[str] = field(default_factory=set)
    ledgers: list[Path] = field(default_factory=list)
    jobs: list[Job] = field(default_factory=list)
    entries: int = 0
    trials: int = 0
    output: bool = False

    def source(self, name: str, arm: Arm) -> Source:
        found = self.sources.setdefault((name, arm.ident), Source(arm))
        if found.arm != arm:
            raise InputError("conflicting arm metadata in raw evidence")
        if len(self.sources) > MAX_RECORDS:
            raise InputError("too many campaign output folders")
        return found

    def observe(self, folder: Path, config: dict[str, Any], result: dict[str, Any], job: Job | None) -> None:
        name = _source_name(self, folder, job)
        identity = _label(result.get("id"))
        if identity is not None:
            if identity in self.trial_ids:
                raise InputError("duplicate trial ID in raw evidence")
            self.trial_ids.add(identity)
        embedded = _obj(result.get("config"))
        docs = (result, config, embedded, job.config if job else {})
        arm = _arm(name, docs, self.matrix)
        task, raw = _task(folder, config, result, self.matrix.get(base_arm(name), {}))
        reward = _reward(folder, result)
        cost, complete = _trial_cost(config, result)
        source = self.source(name, arm)
        if source.raw_tasks.setdefault(task, raw) != raw:
            raise InputError("distinct raw tasks map to one matrix task ID")
        source.observe(task, reward, cost, complete)
        if reward is None:
            self.reasons.add("unmeasured-trials")
        if job:
            if job.arm is not None and job.arm != arm:
                raise InputError("conflicting trial arm metadata within job")
            job.arm = arm
            job.counts[task] = job.counts.get(task, 0) + 1
        self.trials += 1
        if self.trials > _MAX_ATTEMPTS:
            raise InputError("too many raw trials")


def _source_name(scan: Scan, folder: Path, job: Job | None) -> str:
    if job is not None:
        return job.source
    parts = folder.relative_to(scan.root).parts
    if scan.output and parts and parts[0] == "output":
        parts = parts[1:]
    return parts[0] if len(parts) >= 2 else scan.root.name


def _children(scan: Scan, folder: Path) -> tuple[list[Path], set[str]]:
    directories, files = [], set()
    with _directory(folder) as descriptor, os.scandir(descriptor) as entries:
        for entry in entries:
            scan.entries += 1
            if scan.entries > _MAX_ENTRIES:
                raise InputError("raw evidence directory exceeds entry limit")
            if entry.is_symlink():
                raise InputError(f"symlink in raw evidence: {folder / entry.name}")
            if entry.is_dir(follow_symlinks=False):
                directories.append(folder / entry.name)
            elif entry.is_file(follow_symlinks=False):
                files.add(entry.name)
            else:
                raise InputError(f"non-regular raw evidence entry: {folder / entry.name}")
    return sorted(directories), files


def _is_trial(folder: Path, config: dict[str, Any], result: dict[str, Any]) -> bool:
    if any("trial_name" in d for d in (config, result)):
        return True
    if "job_name" in config or "n_total_trials" in result or "stats" in result:
        return False
    marker = bool(config.get("task")) or any(k in result for k in ("agent_result", "seat_results", "verifier_result", "reward"))
    return "__" in folder.name and (marker or os.path.lexists(folder / "verifier/reward.json"))


def _walk(scan: Scan) -> None:
    queue: list[tuple[Path, bool, Job | None]] = [(scan.root, True, None)]
    for _ in range(_MAX_ENTRIES + 1):
        if not queue:
            return
        folder, inspect, job = queue.pop()
        if len(folder.relative_to(scan.root).parts) > _MAX_DEPTH:
            raise InputError("raw evidence exceeds directory depth limit")
        children, files = _children(scan, folder)
        if folder == scan.root:
            scan.output = any(p.name == "output" for p in children)
            scan.matrix = _matrix(folder, files)
        if inspect:
            config, result = _read(folder, "config.json", files), _read(folder, "result.json", files)
            if _is_trial(folder, config, result):
                scan.observe(folder, config, result, job)
                inspect = False
            elif "job_name" in config or "n_total_trials" in result:
                parts = folder.relative_to(scan.root).parts
                if scan.output and parts and parts[0] == "output":
                    parts = parts[1:]
                name = parts[0] if parts else scan.root.name
                job = Job(name, config, result)
                scan.jobs.append(job)
            if inspect and "spend-ledger.jsonl" in files:
                scan.ledgers.append(folder / "spend-ledger.jsonl")
        queue.extend((child, inspect and (folder != scan.root or not scan.output or child.name == "output"), job)
                     for child in reversed(children))
    raise InputError("raw evidence exceeds directory limit")


def _missing_jobs(scan: Scan) -> None:
    for job in scan.jobs:
        expected = _count(job.result.get("n_total_trials"))
        declared = scan.matrix.get(base_arm(job.source), {})
        tasks = [_task_name(t, declared) for t in _entries(job.config.get("tasks"))]
        attempts = _count(job.config.get("n_attempts"))
        if attempts is None and expected is not None and tasks and expected == len(tasks):
            attempts = 1
        actual = sum(job.counts.values())
        if expected is not None and expected > actual:
            scan.reasons.add("missing-trials")
            if job.arm is not None:
                source = scan.source(job.source, job.arm)
                source.missing = True
                for cell in source.cells.values():
                    cell.complete = False
        if tasks and None not in tasks and len(set(tasks)) != len(tasks):
            raise InputError("duplicate canonical task in job declaration")
        if attempts is None or not tasks or None in tasks or len(set(tasks)) != len(tasks):
            continue
        if attempts * len(tasks) > _MAX_ATTEMPTS:
            raise InputError("too many expected raw trials")
        for task in tasks:
            assert task is not None
            missing = max(0, attempts - job.counts.get(task, 0))
            if not missing:
                continue
            scan.reasons.add("missing-trials")
            arm = job.arm or _arm(job.source, (job.config,), scan.matrix)
            source = scan.source(job.source, arm)
            cell = source.cells.setdefault(task, Cell())
            cell.attempts.extend([None] * missing)
            cell.complete = False
            scan.trials += missing
            if scan.trials > _MAX_ATTEMPTS or len(source.cells) > MAX_TASKS:
                raise InputError("too many expected raw trials")


def _settle(row: dict[str, Any]) -> tuple[float | None, int | None, bool]:
    actual = _obj(row.get("actual"))
    if actual:
        cost = _number(actual.get("recorded_usd"), cost=True)
        complete = cost is not None and not actual.get("error") and all(
            (_count(actual.get(key)) or 0) == 0 for key in ("seats_without_cost", "unreadable_results", "unknown_trials"))
        return cost, _count(actual.get("trials")), complete
    cost = _number(row.get("actual_usd", row.get("recorded_usd")), cost=True)
    return cost, _count(row.get("n_trials", row.get("trials"))), cost is not None


def _ledger_rows(scan: Scan) -> dict[tuple[str, str], list[dict[str, Any]]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    seen: set[tuple[Any, ...]] = set()
    sources: dict[str, set[tuple[str, str]]] = {}
    physical: dict[str, set[tuple[str, str]]] = {}
    for key in scan.sources:
        physical.setdefault(key[0], set()).add(key)
        for alias in set(key):
            sources.setdefault(alias, set()).add(key)
    reserves: dict[tuple[tuple[str, str], str | None], int] = {}
    settled: dict[tuple[tuple[str, str], str | None], int] = {}
    for path in sorted(scan.ledgers):
        for row in read_ledger(path):
            event = row.get("event")
            if event not in ("reserve", "settle", "void"):
                continue
            arm = _label(row.get("arm", row.get("arm_id")))
            found = physical.get(arm or "") or sources.get(arm or "", set())
            if len(found) != 1:
                scan.reasons.add("unattributed-arm-spend")
                for source_key in found:
                    for cell in scan.sources[source_key].cells.values():
                        cell.complete = False
                continue
            source_key = next(iter(found))
            writer = _label(row.get("campaign", row.get("experiment")))
            group_key = (source_key, writer)
            if event == "reserve":
                reserves[group_key] = reserves.get(group_key, 0) + 1
                continue
            settled[group_key] = settled.get(group_key, 0) + 1
            if event == "void":
                continue
            cost, count, complete = _settle(row)
            key = (source_key, writer, cost, count, complete, bool(row.get("actual")),
                   _label(row.get("ts_utc", row.get("ts"))))
            if key not in seen:
                grouped.setdefault(source_key, []).append(row)
                seen.add(key)
            if len(seen) > _MAX_ATTEMPTS:
                raise InputError("too many settlement records")
    for key, count in reserves.items():
        if count > settled.get(key, 0):
            scan.reasons.add("unsettled-arm-spend")
            grouped.pop(key[0], None)
            for cell in scan.sources[key[0]].cells.values():
                cell.complete = False
    return grouped


def _ledger_total(rows: list[dict[str, Any]]) -> tuple[float | None, int | None, bool]:
    writers = {_label(r.get("campaign", r.get("experiment"))) for r in rows}
    values = [_settle(r) for r in rows]
    if len(writers) != 1:
        return None, None, False
    if len(set(values)) == 1:
        return values[-1]
    if all(isinstance(r.get("actual"), dict) for r in rows):
        last = values[-1]
        if last[0] is not None and last[1] is not None and all(
            c is not None and n is not None and c <= last[0] and n <= last[1] for c, n, _ in values):
            return last
    return None, None, False


def _apply_spend(scan: Scan) -> None:
    grouped = _ledger_rows(scan)
    for name, rows in sorted(grouped.items()):
        source = scan.sources[name]
        cost, count, complete = _ledger_total(rows)
        cells = list(source.cells.values())
        known = math.fsum(v for cell in cells for v in cell.costs)
        matched = count is None or count == source.observed
        missing = sum(len(cell.attempts) for cell in cells) != source.observed
        if complete and matched and not missing and not source.missing and cost is not None:
            if len(cells) == 1 and (cost >= known or math.isclose(cost, known, abs_tol=1e-6)):
                cells[0].costs = [max(cost, known)]
                cells[0].complete = True
                continue
            if all(c.complete for c in cells) and math.isclose(cost, known, rel_tol=1e-6, abs_tol=1e-6):
                continue
        scan.reasons.add("unattributed-arm-spend")
        for cell in cells:
            cell.complete = False


def _bundle(scan: Scan) -> dict[str, Any]:
    merged: dict[str, tuple[Arm, dict[str, Cell]]] = {}
    for _, source in sorted(scan.sources.items()):
        arm = source.arm
        prior, cells = merged.setdefault(arm.ident, (arm, {}))
        if prior != arm:
            raise InputError("conflicting arm classes or waves")
        if arm.cls == "unknown":
            scan.reasons.add("unknown-arm-class")
        for task, cell in source.cells.items():
            target = cells.setdefault(task, Cell())
            target.attempts.extend(cell.attempts)
            target.costs.extend(cell.costs)
            target.complete &= cell.complete
    missing = set(scan.matrix) - {base_arm(name) for name, _ in scan.sources}
    if missing:
        scan.reasons.update(("missing-arms", "missing-trials"))
        for name in sorted(missing):
            arm = _arm(name, (), scan.matrix)
            merged.setdefault(arm.ident, (arm, {}))
    if not merged and "missing-trials" not in scan.reasons:
        raise InputError("no recognized Harbor trials")
    if len(merged) > MAX_ARMS:
        raise InputError("too many raw evidence arms")
    records, attempts = [], {}
    for ident, (arm, cells) in sorted(merged.items()):
        attempts[ident] = {}
        for task, cell in sorted(cells.items()):
            attempts[ident][task] = cell.attempts
            if (row := cell.record(task, arm)) is not None:
                records.append(row)
                if len(records) > MAX_RECORDS:
                    raise InputError("too many task-arm cells")
    return {"records": records, "_arm_attempts": attempts, "_reasons": sorted(scan.reasons)}


def raw_bundle(path: Path) -> dict[str, Any]:
    try:
        if not stat.S_ISDIR(input_stat(path).st_mode):
            raise InputError("raw evidence must be a non-symlink directory")
        scan = Scan(path)
        _walk(scan)
        _missing_jobs(scan)
        _apply_spend(scan)
        return _bundle(scan)
    except OSError as error:
        raise InputError(f"cannot read raw evidence: {error}") from error
