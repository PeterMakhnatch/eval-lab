from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from random import Random
from typing import Any

from evallab.evidence import atif
from evallab.evidence.atif import TrialTrajectoryProjection, project_trial
from evallab.results import JobRecord, TrialRecord, load_job
from evallab.sim.engine import STEP_LIMIT, Simulation

_STEP_BUDGET = 10
_MIN_TRIALS = 4
_MAX_TRIALS = 8
_VALIDATOR = "internal-atif-v1"
_UNSUPPORTED = ("ATIF-v0.9", "ATIF-v1.9", "ATIF-v1.10", "ATIF-v2.0")
_MISSING_PATH = "subagents/missing-child.json"
_CYCLE_PATHS = ("agent/trajectory-cycle.json", "subagents/cycle-peer.json")
_SHARED_PATH = "subagents/shared.json"

Calls = tuple[int, ...]
Ref = tuple[int, dict[str, str]]


@dataclass(frozen=True, slots=True)
class _Shape:
    name: str
    trial: int
    calls: Calls
    children: tuple[Calls, ...]
    minor: int
    variant: int


@dataclass(frozen=True, slots=True)
class _Expect:
    source_path: str
    embedded_path: str | None
    status: str
    validator: str
    error: str | None
    steps: int
    tool_calls: int


Built = tuple[Mapping[str, str | bytes | Path], list[_Expect]]


def _calls(rng: Random, low: int, high: int) -> Calls:
    assert 1 <= low <= high <= 4
    return tuple(rng.randint(0, 2) for _ in range(rng.randint(low, high)))


def _plan(rng: Random) -> list[_Shape]:
    trials = rng.randint(_MIN_TRIALS, _MAX_TRIALS)
    order = list(_BUILDERS)
    rng.shuffle(order)
    shapes: list[_Shape] = []
    for index, name in enumerate(order):
        trial = index if index < trials else rng.randrange(trials)
        children = tuple(_calls(rng, 1, 3) for _ in range(rng.randint(1, 2)))
        shapes.append(
            _Shape(name, trial, _calls(rng, 2, 4), children, rng.randrange(9), rng.randrange(1000))
        )
    assert len(shapes) == len(_BUILDERS)
    assert {shape.trial for shape in shapes} == set(range(trials))
    return sorted(shapes, key=lambda shape: (shape.trial, shape.name))


def _step(index: int, count: int, refs: tuple[Ref, ...]) -> dict[str, Any]:
    assert index >= 1 and 0 <= count <= 2
    step: dict[str, Any] = {"step_id": index, "source": "agent", "message": f"step {index}"}
    calls = [
        {
            "tool_call_id": f"call-{index}-{position}",
            "function_name": "bash",
            "arguments": {"command": f"echo {index}.{position}"},
        }
        for position in range(count)
    ]
    results: list[dict[str, Any]] = [
        {"source_call_id": call["tool_call_id"], "content": f"out {call['tool_call_id']}"}
        for call in calls
    ]
    results.extend(
        {"content": "subagent", "subagent_trajectory_ref": [ref]} for at, ref in refs if at == index
    )
    if calls:
        step["tool_calls"] = calls
    if results:
        step["observation"] = {"results": results}
    return step


def _payload(
    calls: Calls, minor: int, refs: tuple[Ref, ...] = (), continued: str | None = None
) -> dict[str, Any]:
    assert all(1 <= at <= len(calls) for at, _ in refs)
    payload: dict[str, Any] = {
        "schema_version": f"ATIF-v1.{minor}",
        "session_id": "sim-session",
        "agent": {"name": "sim-agent", "version": "1.0"},
        "steps": [_step(index, count, refs) for index, count in enumerate(calls, start=1)],
    }
    if continued is not None:
        payload["continued_trajectory_ref"] = continued
    return payload


def _text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True)


def _doc(path: str, calls: Calls, status: str = "valid", error: str | None = None) -> _Expect:
    return _Expect(path, None, status, _VALIDATOR, error, len(calls), sum(calls))


def _ref(path: str) -> dict[str, str]:
    return {"trajectory_id": Path(path).stem, "trajectory_path": path}


def _valid(shape: _Shape) -> Built:
    path = "agent/trajectory.json"
    return {path: _text(_payload(shape.calls, shape.minor))}, [_doc(path, shape.calls)]


def _unsupported(shape: _Shape) -> Built:
    path = "agent/run-unsupported.json"
    version = _UNSUPPORTED[shape.variant % len(_UNSUPPORTED)]
    payload = _payload(shape.calls, shape.minor)
    payload["schema_version"] = version
    error = f"unsupported schema_version {version!r}"
    return {path: _text(payload)}, [_doc(path, shape.calls, "unsupported", error)]


def _no_agent_name(shape: _Shape) -> Built:
    path = "agent/trajectory-no-agent-name.json"
    payload = _payload(shape.calls, shape.minor)
    variant = shape.variant % 3
    if variant == 0:
        del payload["agent"]
    else:
        payload["agent"] = {"version": "1.0"} if variant == 1 else {"name": 7, "version": "1.0"}
    error = "agent.name must be a string"
    return {path: _text(payload)}, [_doc(path, shape.calls, "invalid", error)]


def _empty_steps(shape: _Shape) -> Built:
    path = "agent/trajectory-empty-steps.json"
    payload = _payload(shape.calls, shape.minor)
    payload["steps"] = []
    error = "steps must be a non-empty array"
    return {path: _text(payload)}, [_doc(path, (), "invalid", error)]


def _broken_json(shape: _Shape) -> Built:
    path = "agent/trajectory-broken-json.json"
    text = _text(_payload(shape.calls, shape.minor))
    cut = 1 + shape.variant % (len(text) - 1)
    assert 1 <= cut < len(text)
    files: dict[str, str | bytes] = {path: text[:cut]}
    expects = [_Expect(path, None, "invalid", "json", "JSONDecodeError: ", 0, 0)]
    for name, data in (("non-utf8", b'"\xff"'), ("nul", b'"\0"'), ("empty", b"")):
        path = f"agent/trajectory-{name}.json"
        files[path] = data
        error = "UnicodeDecodeError: " if name == "non-utf8" else "JSONDecodeError: "
        expects.append(_Expect(path, None, "invalid", "json", error, 0, 0))
    return files, expects


def _embedded(shape: _Shape) -> Built:
    path = "agent/trajectory-embedded.json"
    payload = _payload(shape.calls, shape.minor, ((1, {"trajectory_id": "sub-0"}),))
    children = []
    expects = [_doc(path, shape.calls)]
    for index, calls in enumerate(shape.children):
        child = _payload(calls, shape.minor)
        child["trajectory_id"] = f"sub-{index}"
        children.append(child)
        embedded = f"subagent:sub-{index}"
        expects.append(_Expect(path, embedded, "valid", _VALIDATOR, None, len(calls), sum(calls)))
    payload["subagent_trajectories"] = children
    return {path: _text(payload)}, expects


def _sibling_ref(shape: _Shape) -> Built:
    path = "agent/trajectory-sibling.json"
    in_agent = shape.variant % 2 == 0
    child = "agent/sibling-child.json" if in_agent else "subagents/sibling-child.json"
    reference = "sibling-child.json" if in_agent else "../subagents/sibling-child.json"
    child_calls = shape.children[0]
    files = {
        path: _text(_payload(shape.calls, shape.minor, ((1, _ref(reference)),))),
        child: _text(_payload(child_calls, shape.minor)),
    }
    return files, [_doc(path, shape.calls), _doc(child, child_calls)]


def _missing_ref(shape: _Shape) -> Built:
    path = "agent/trajectory-missing.json"
    reference = f"../{_MISSING_PATH}"
    at = 1 + shape.variant % len(shape.calls)
    files = {path: _text(_payload(shape.calls, shape.minor, ((at, _ref(reference)),)))}
    error = f"trajectory reference is missing: {reference!r}"
    return files, [_doc(path, shape.calls, "invalid", error)]


def _escape_ref(shape: _Shape) -> Built:
    path = "agent/trajectory-escape.json"
    reference = "../../escape.json"
    at = 1 + shape.variant % len(shape.calls)
    files = {
        path: _text(_payload(shape.calls, shape.minor, ((at, _ref(reference)),))),
        "../escape.json": _text(_payload(shape.children[0], shape.minor)),
    }
    error = f"trajectory reference escapes trial directory: {reference!r}"
    return files, [_doc(path, shape.calls, "invalid", error)]


def _absolute_ref(shape: _Shape) -> Built:
    path = "agent/trajectory-absolute.json"
    child = "subagents/absolute-child.json"
    child_calls = shape.children[0]
    files = {
        path: _text(_payload(shape.calls, shape.minor, ((1, _ref(f"/{child}")),))),
        child: _text(_payload(child_calls, shape.minor)),
    }
    return files, [_doc(path, shape.calls), _doc(child, child_calls)]


def _cycle(shape: _Shape) -> Built:
    root, peer = _CYCLE_PATHS
    twice = "agent/trajectory-twice.json"
    peer_calls = shape.children[0]
    shared_calls = shape.children[-1]
    shared = _ref(f"../{_SHARED_PATH}")
    files = {
        root: _text(_payload(shape.calls, shape.minor, ((1, _ref(f"../{peer}")),))),
        peer: _text(_payload(peer_calls, shape.minor, continued=f"../{root}")),
        twice: _text(_payload(shape.calls, shape.minor, ((1, shared), (2, shared)))),
        _SHARED_PATH: _text(_payload(shared_calls, shape.minor)),
    }
    expects = [
        _doc(root, shape.calls),
        _doc(peer, peer_calls),
        _doc(twice, shape.calls),
        _doc(_SHARED_PATH, shared_calls),
    ]
    return files, expects


def _symlinks(shape: _Shape) -> Built:
    files: dict[str, str | Path] = {"../outside.json": _text(_payload(shape.calls, shape.minor))}
    expects = []
    for name, target, reason in (
        ("outside", "../outside.json", "escapes trial directory"),
        ("loop", "child-loop.json", ""),
        ("broken", "absent.json", "is missing"),
    ):
        child = f"child-{name}.json"
        reference = f"../{child}"
        parent = f"agent/trajectory-ref-{name}.json"
        files[child] = Path(target)
        files[f"agent/trajectory-link-{name}.json"] = Path(reference)
        files[parent] = _text(_payload(shape.calls, shape.minor, ((1, _ref(reference)),)))
        error = f"trajectory reference {reason}: {reference!r}" if reason else "trajectory reference "
        expects.append(_doc(parent, shape.calls, "invalid", error))
    return files, expects


_MALFORMED = "agent/trajectory-malformed.json"


def _malformed(shape: _Shape) -> Built:
    payload = _payload((0, 1, 1), shape.minor)
    wrong, mixed, control = payload["steps"]
    wrong.update(tool_calls={"not": "a list"}, llm_call_count=True, metrics={
        "prompt_tokens": "8", "completion_tokens": False, "cost_usd": float("nan"),
    })
    mixed["tool_calls"].extend([None, {"tool_call_id": 7, "function_name": "bash"}])
    mixed["metrics"] = ["not", "an", "object"]
    control["metrics"] = {"prompt_tokens": 5, "cached_tokens": 2, "cost_usd": 1.5}
    payload["final_metrics"] = {
        "total_prompt_tokens": -3, "total_completion_tokens": True,
        "total_cached_tokens": 6.5, "total_cost_usd": float("inf"),
    }
    error = "steps[0].tool_calls must be an array"
    return {_MALFORMED: _text(payload)}, [_doc(_MALFORMED, (0, 1, 1), "invalid", error)]


def _check_malformed(sim: Simulation, projection: TrialTrajectoryProjection) -> None:
    doc, = (d for d in projection.trajectories if d.source_path == _MALFORMED)
    steps = {s.step_id: s for s in projection.steps if s.document_id == doc.document_id}
    for index in (1, 2):
        step = steps[index]
        sim.require((step.prompt_tokens, step.completion_tokens, step.cost_usd, step.llm_call_count)
                    == (None, None, None, 0), "atif_bad_metric_types_not_usage")
    step = steps[3]
    sim.require((step.prompt_tokens, step.cached_tokens, step.cost_usd, step.llm_call_count)
                == (5, 2, 1.5, 1), "atif_valid_step_usage")
    sim.require((doc.completion_tokens, doc.cached_tokens, doc.cost_usd, doc.llm_call_count)
                == (None, None, None, 1), "atif_bad_final_metric_types")
    sim.require(doc.prompt_tokens in (None, -3), "atif_negative_tokens_not_invented_usage")
    sim.note(atif_invalid_document_prompt_tokens=doc.prompt_tokens)
    calls = {(c.step_id, c.tool_call_id) for c in projection.tool_calls if c.document_id == doc.document_id}
    sim.require(calls == {(2, "call-2-0"), (3, "call-3-0")}, "atif_only_identified_calls")


_GRAPH_ROOT = "agent/trajectory-diamond.json"
_CHAIN = "subagents/chain-"
_CHAIN_VISITS = 16


def _graph(shape: _Shape) -> Built:
    left, right, shared = (f"subagents/{name}.json" for name in ("left", "right", "join"))
    root = _payload(shape.calls, shape.minor)
    results = root["steps"][0].setdefault("observation", {}).setdefault("results", [])
    refs = [_ref(f"../{path}") for path in (left, right)]
    results.append({"content": "branches", "subagent_trajectory_ref": refs})
    files = {_GRAPH_ROOT: _text(root)}
    expects = [_doc(_GRAPH_ROOT, shape.calls)]
    depth = _CHAIN_VISITS + 2 + shape.variant % 4
    foreign = "agent/trajectory-foreign.json"
    nodes = [
        (left, "join.json", False), (right, "join.json", True), (shared, None, True),
        (foreign, f"../{_CHAIN}00.json", False),
    ]
    for i in range(depth):
        after = f"chain-{i + 1:02}.json" if i + 1 < depth else f"../{foreign}"
        nodes.append((f"{_CHAIN}{i:02}.json", after, True))
    version = _UNSUPPORTED[shape.variant % len(_UNSUPPORTED)]
    for i, (path, after, supported) in enumerate(nodes):
        calls = shape.children[i % len(shape.children)]
        payload = _payload(calls, shape.minor, continued=after)
        want = _doc(path, calls)
        if not supported:
            payload["schema_version"] = version
            want = _doc(path, calls, "unsupported", f"unsupported schema_version {version!r}")
        files[path] = _text(payload)
        expects.append(want)
    return files, expects


_BUILDERS: dict[str, Callable[[_Shape], Built]] = {
    "valid": _valid,
    "unsupported": _unsupported,
    "no-agent-name": _no_agent_name,
    "empty-steps": _empty_steps,
    "broken-json": _broken_json,
    "embedded": _embedded,
    "sibling-ref": _sibling_ref,
    "missing-ref": _missing_ref,
    "escape-ref": _escape_ref,
    "absolute-ref": _absolute_ref,
    "cycle": _cycle,
    "symlinks": _symlinks,
    "malformed": _malformed,
    "graph": _graph,
}


@contextmanager
def _bounded_loads(
    sim: Simulation, root: Path, expects: list[_Expect], chain_budget: int | None
) -> Iterator[None]:
    allowed = {want.source_path for want in expects}
    visits: Counter[str] = Counter()
    original = atif._load_json

    def counted(path: Path) -> tuple[Any | None, str | None]:
        nonlocal chain_budget
        resolved = path.resolve(strict=True)
        sim.require(resolved.is_relative_to(root), "atif_load_inside_trial")
        relative = resolved.relative_to(root).as_posix()
        sim.require(relative in allowed, "atif_only_expected_documents_read")
        visits[relative] += 1
        sim.require(visits[relative] <= 1 + relative.startswith("agent/"), "atif_per_file_load_bound")
        if chain_budget is not None and relative.startswith(_CHAIN):
            if not chain_budget:
                return None, "OSError: simulated chain read budget exhausted"
            chain_budget -= 1
        return original(path)

    namespace = vars(atif)
    assert namespace["_load_json"] is original
    namespace["_load_json"] = counted
    try:
        yield
    finally:
        namespace["_load_json"] = original


def _snapshot(root: Path) -> dict[Path, bytes | Path | None]:
    return {
        p.relative_to(root): p.readlink() if p.is_symlink() else p.read_bytes() if p.is_file() else None
        for p in root.rglob("*")
    }


@contextmanager
def _read_only(sim: Simulation, job: JobRecord) -> Iterator[None]:
    caller, disk = deepcopy(job), _snapshot(job.path)
    yield
    sim.require(job == caller, "atif_caller_unchanged")
    sim.require(_snapshot(job.path) == disk, "atif_disk_unchanged")


def _digest(projection: TrialTrajectoryProjection) -> str:
    return hashlib.sha256(repr(projection).encode()).hexdigest()


class AtifSimulation:
    def __init__(self, sim: Simulation, root: Path) -> None:
        assert sim.step + _STEP_BUDGET <= STEP_LIMIT
        self.sim = sim
        self.root = root
        self.start_step = sim.step
        root.mkdir(parents=True, exist_ok=True)
        assert root.is_dir()

    def run(self) -> None:
        sim = self.sim
        plan_seed = sim.rng.getrandbits(64)
        shapes = _plan(Random(plan_seed))
        sim.require(_plan(Random(plan_seed)) == shapes, "atif_plan_deterministic")
        trials = 1 + max(shape.trial for shape in shapes)
        sim.begin("atif-plan", trials=trials, shapes=[[s.trial, s.name] for s in shapes])
        expects = self._write_job(self.root / "first", shapes, trials)
        self._write_job(self.root / "second", shapes, trials)
        first = load_job(self.root / "first")
        sim.require(len(first.trials) == trials, "atif_job_trial_count")
        projected = []
        with _read_only(sim, first):
            for index, trial in enumerate(first.trials):
                names = [s.name for s in shapes if s.trial == index]
                sim.begin("atif-trial", trial=index, shapes=names)
                projection = self._project(first, trial, expects[index])
                projected.append(projection)
                self._check_trial(projection, expects[index])
                sim.require(self._project(first, trial, expects[index]) == projection,
                            "atif_reprojection_identical")
        sim.begin("atif-replay", trials=trials)
        second = load_job(self.root / "second")
        with _read_only(sim, second):
            for trial, wants, original in zip(second.trials, expects, projected, strict=True):
                sim.require(self._project(second, trial, wants) == original, "atif_replay_identical_facts")
        index = next(s.trial for s in shapes if s.name == "graph")
        self._check_graph(second, index, expects[index], projected[index])
        sim.note(atif_digests=[_digest(projection) for projection in projected])
        sim.require(sim.step - self.start_step <= _STEP_BUDGET, "atif_step_budget")

    def _check_graph(self, job: JobRecord, index: int, wants: list[_Expect],
                     original: TrialTrajectoryProjection) -> None:
        path = job.trials[index].path / _GRAPH_ROOT
        payload = json.loads(path.read_bytes())
        refs = payload["steps"][0]["observation"]["results"][-1]["subagent_trajectory_ref"]
        assert len(refs) == 2 and refs[0] != refs[1]
        ref_facts = [o for o in original.observations if o.source_path == _GRAPH_ROOT and o.subagent_ref_count]
        self.sim.require(len(ref_facts) == 1 and ref_facts[0].subagent_ref_count == len(refs),
                         "atif_diamond_records_both_references")
        refs.reverse()
        data = _text(payload).encode()
        path.write_bytes(data)
        source_hash = "sha256:" + hashlib.sha256(data).hexdigest()
        ref_data = json.dumps(refs, sort_keys=True, separators=(",", ":")).encode()
        ref_hash = "sha256:" + hashlib.sha256(ref_data).hexdigest()
        job = load_job(job.path)
        trial = job.trials[index]
        with _read_only(self.sim, job):
            permuted = self._project(job, trial, wants)
            cut = f"{_CHAIN}{_CHAIN_VISITS:02}.json"
            prefix = [w for w in wants if not w.source_path.startswith(_CHAIN) or w.source_path < cut]
            prefix.append(_Expect(cut, None, "invalid", "json", "OSError: simulated chain", 0, 0))
            self._check_trial(self._project(job, trial, prefix, _CHAIN_VISITS), prefix)
        for table in ("trajectories", "steps", "tool_calls", "observations"):
            expected = []
            for fact in getattr(original, table):
                if fact.source_path == _GRAPH_ROOT:
                    self.sim.require(fact.source_sha256 != source_hash, "atif_permutation_changes_source")
                    fact = replace(fact, source_sha256=source_hash)
                    if isinstance(fact, atif.ObservationFact) and fact.subagent_ref_count == 2:
                        self.sim.require(fact.subagent_refs_sha256 != ref_hash, "atif_reference_order_changed")
                        fact = replace(fact, subagent_refs_sha256=ref_hash)
                expected.append(fact)
            self.sim.require(Counter(expected) == Counter(getattr(permuted, table)),
                             f"atif_permutation_preserves_{table}")

    def _write_job(self, job_dir: Path, shapes: list[_Shape], trials: int) -> list[list[_Expect]]:
        assert _MIN_TRIALS <= trials <= _MAX_TRIALS
        now = self.sim.runtime.now().isoformat()
        expects: list[list[_Expect]] = []
        for index in range(trials):
            trial_dir = job_dir / f"trial-{index}"
            (trial_dir / "agent").mkdir(parents=True)
            result = {"id": f"trial-{self.sim.seed}-{index}", "task_name": "simulation-task"}
            result.update(trial_name=f"atif-{index}", finished_at=now)
            (trial_dir / "result.json").write_text(json.dumps(result, sort_keys=True))
            trial_expects: list[_Expect] = []
            for shape in shapes:
                if shape.trial != index:
                    continue
                files, documents = _BUILDERS[shape.name](shape)
                for relative, content in files.items():
                    target = trial_dir / relative
                    assert target.parent.resolve().is_relative_to(job_dir)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    assert not (target.is_symlink() or target.exists())
                    if isinstance(content, Path):
                        target.symlink_to(content)
                    else:
                        target.write_bytes(content.encode() if isinstance(content, str) else content)
                trial_expects.extend(documents)
            expects.append(trial_expects)
        job = {"id": f"atif-job-{self.sim.seed}", "finished_at": now}
        job.update(n_total_trials=trials, stats={})
        (job_dir / "result.json").write_text(json.dumps(job, sort_keys=True))
        return expects

    def _project(
        self, job: JobRecord, trial: TrialRecord, expects: list[_Expect], chain_budget: int | None = None
    ) -> TrialTrajectoryProjection:
        with _bounded_loads(self.sim, trial.path, expects, chain_budget):
            return project_trial(job, trial)

    def _check_trial(
        self, projection: TrialTrajectoryProjection, expects: list[_Expect]
    ) -> None:
        sim = self.sim
        facts = projection.trajectories
        keys = Counter((fact.source_path, fact.embedded_path) for fact in facts)
        wanted = Counter((want.source_path, want.embedded_path) for want in expects)
        sim.note(documents=len(facts), expected=len(expects))
        sim.require(keys == wanted, "atif_documents_projected_once")
        by_key = {(fact.source_path, fact.embedded_path): fact for fact in facts}
        for want in expects:
            fact = by_key[(want.source_path, want.embedded_path)]
            sim.require(fact.validation_status == want.status, "atif_validation_status")
            sim.require(fact.validator == want.validator, "atif_validator")
            if want.error is None:
                sim.require(fact.validation_error is None, "atif_valid_has_no_error")
            else:
                error = fact.validation_error or ""
                sim.require(error.startswith(want.error), "atif_validation_error_prefix")
            steps = [step for step in projection.steps if step.document_id == fact.document_id]
            calls = [call for call in projection.tool_calls if call.document_id == fact.document_id]
            sim.require(fact.step_count == want.steps == len(steps), "atif_step_fact_count")
            sim.require(len(calls) == want.tool_calls, "atif_tool_call_fact_count")
        sim.require(len(projection.steps) == sum(w.steps for w in expects), "atif_step_total")
        sim.require(
            len(projection.tool_calls) == sum(w.tool_calls for w in expects), "atif_tool_call_total"
        )
        if (_MALFORMED, None) in by_key:
            _check_malformed(sim, projection)
